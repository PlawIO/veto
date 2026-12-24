"""
Aiohttp-based Veto intercept proxy.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import re
from collections.abc import Callable, Iterable
from typing import Any, Literal

import aiohttp
from aiohttp import ClientConnectionError, ClientResponse, web
from yarl import URL

from veto.core.tool_functions import describe_call_problem
from veto.core.veto import Veto, VetoOptions
from veto.proxy.anthropic_interceptor import (
    AnthropicPendingToolUse,
    finalize_anthropic_tool_use,
    merge_anthropic_tool_use_delta,
    parse_anthropic_sse_lines,
    synth_anthropic_blocked_event,
)
from veto.proxy.interceptor import (
    PendingToolCall,
    finalize_tool_call,
    list_pending_calls,
    list_tool_calls,
    merge_tool_call_deltas,
    parse_sse_line,
    synth_blocked_event,
)
from veto.proxy.sse import read_event_data, read_events, read_lines
from veto.proxy.types import ProxyConfig, ResolvedProxyFormat
from veto.utils.tool_arguments import read_tool_arguments

MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "trailers",
    "transfer-encoding",
    "upgrade",
}
#: Files are sent as they are, and a provider doesn't look for tools in them.
UPLOAD_CONTENT_TYPE = re.compile(r"\s*(multipart/|audio/|image/|video/|application/(octet-stream|pdf))", re.IGNORECASE)

ToolCall = tuple[Any, Any]


def _list_openai_calls(answer: dict[str, Any]) -> list[ToolCall]:
    choices = answer.get("choices")
    return [
        (call.name, {"input": call.input} if call.is_custom else read_tool_arguments(call.input))
        for choice in (choices if isinstance(choices, list) else [])
        if isinstance(choice, dict)
        for call in list_tool_calls(choice.get("message"))
    ]


def _block_openai_answer(answer: dict[str, Any], reason: str) -> dict[str, Any]:
    message = {"role": "assistant", "content": f"[BLOCKED by veto] {reason}"}
    return {**answer, "choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}


def _list_anthropic_calls(message: dict[str, Any]) -> list[ToolCall]:
    content = message.get("content")
    return [
        (block.get("name"), read_tool_arguments(block.get("input")))
        for block in (content if isinstance(content, list) else [])
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]


def _block_anthropic_message(message: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        **message,
        "content": [{"type": "text", "text": f"[BLOCKED by veto] {reason}"}],
        "stop_reason": "end_turn",
    }


class ProxyServer:
    def __init__(self, config: ProxyConfig):
        self.config = config
        self._veto: Veto | None = None
        self._app: web.Application | None = None
        self._session: aiohttp.ClientSession | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._port: int | None = None
        self._active_requests = 0
        self._active_requests_drained = asyncio.Event()
        self._active_requests_drained.set()
        self._stopping = False

    @property
    def port(self) -> int:
        if self._port is None:
            raise RuntimeError("Proxy server is not started")
        return self._port

    @property
    def is_running(self) -> bool:
        return self._runner is not None and self._site is not None and self._port is not None

    async def start(self) -> "ProxyServer":
        if self.is_running:
            return self

        self._stopping = False
        self._active_requests = 0
        self._active_requests_drained.set()
        self._veto = await Veto.init(VetoOptions(config_dir=self.config.config_dir))
        self._session = aiohttp.ClientSession(auto_decompress=False)
        self._app = web.Application()
        self._app.router.add_route("*", "/{tail:.*}", self._handle_request)
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, host="127.0.0.1", port=self.config.port)

        try:
            await self._site.start()
        except Exception:
            await self.stop()
            raise

        server = self._site._server
        port = self._extract_server_port(server)
        if port is None:
            await self.stop()
            raise RuntimeError("Proxy server failed to start")
        self._port = port
        return self

    async def stop(self) -> None:
        self._stopping = True

        if self._site is not None:
            await self._site.stop()
        self._site = None

        if self._runner is not None:
            await self._runner.shutdown()
            await self._active_requests_drained.wait()
            await self._runner.cleanup()
        self._runner = None
        self._app = None
        self._port = None

        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

        if self._veto is not None:
            await self._veto.close()
        self._veto = None

    async def close(self) -> None:
        await self.stop()

    async def __aenter__(self) -> "ProxyServer":
        return await self.start()

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        _ = (exc_type, exc, tb)
        await self.stop()

    def _require_runtime(self) -> tuple[Veto, aiohttp.ClientSession]:
        if self._veto is None or self._session is None:
            raise RuntimeError("Proxy server is not started")
        return self._veto, self._session

    @property
    def _only_records(self) -> bool:
        """Log and shadow modes pass on what the proxy can't check."""
        veto, _ = self._require_runtime()
        return veto._only_records

    def _warn(self, message: str) -> None:
        veto, _ = self._require_runtime()
        veto._logger.warn(message)

    def _error(self, message: str) -> None:
        veto, _ = self._require_runtime()
        veto._logger.error(message)

    def _resolve_format(self) -> ResolvedProxyFormat:
        if self.config.format in ("openai", "anthropic"):
            return self.config.format
        return "anthropic" if "anthropic" in self.config.target else "openai"

    @staticmethod
    def _extract_server_port(server: object) -> int | None:
        sockets = getattr(server, "sockets", None)
        if not isinstance(sockets, (list, tuple)) or not sockets:
            return None
        first_socket = sockets[0]
        get_sock_name = getattr(first_socket, "getsockname", None)
        if not callable(get_sock_name):
            return None
        address = get_sock_name()
        if not isinstance(address, tuple) or len(address) < 2:
            return None
        port = address[1]
        return port if isinstance(port, int) else None

    @staticmethod
    def _sanitize_response_headers(
        headers: aiohttp.typedefs.LooseHeaders,
        *,
        streaming: bool,
        content_length: int | None = None,
    ) -> dict[str, str]:
        sanitized: dict[str, str] = {}
        for key, value in dict(headers).items():
            lower = key.lower()
            if lower in HOP_BY_HOP_HEADERS:
                continue
            if streaming and lower == "content-length":
                continue
            sanitized[key] = str(value)
        if content_length is not None:
            sanitized["Content-Length"] = str(content_length)
        return sanitized

    def _build_upstream_url(self, request: web.Request) -> URL:
        target = URL(self.config.target)
        return target.with_path(request.rel_url.path).with_query(request.rel_url.query)

    def _build_upstream_headers(
        self,
        request: web.Request,
        body_length: int,
        *,
        intercepting: bool,
    ) -> dict[str, str]:
        target = URL(self.config.target)
        headers = {key: value for key, value in request.headers.items()}
        connection_header = request.headers.get("Connection", "")
        connection_tokens = {
            token.strip().lower()
            for token in connection_header.split(",")
            if token.strip()
        }
        strip_headers = HOP_BY_HOP_HEADERS | connection_tokens | {"proxy-connection"}
        headers = {
            key: value
            for key, value in headers.items()
            if key.lower() not in strip_headers
        }
        headers["Host"] = target.authority
        headers.pop("Content-Length", None)
        if intercepting:
            headers["Accept-Encoding"] = "identity"
        headers["Content-Length"] = str(body_length)
        return headers

    @staticmethod
    def _is_intercept_target(path: str, fmt: ResolvedProxyFormat) -> bool:
        if fmt == "openai":
            return "/chat/completions" in path
        if "/v1/messages/batches" in path:
            return path.rstrip("/").endswith("/results")
        return "/v1/messages" in path

    async def _track_request_start(self) -> bool:
        if self._stopping:
            return False
        self._active_requests += 1
        self._active_requests_drained.clear()
        return True

    def _track_request_finish(self) -> None:
        self._active_requests = max(0, self._active_requests - 1)
        if self._active_requests == 0:
            self._active_requests_drained.set()

    @staticmethod
    async def _read_request_body(request: web.Request) -> bytes | None:
        chunks: list[bytes] = []
        body_size = 0
        async for chunk in request.content.iter_chunked(65536):
            body_size += len(chunk)
            if body_size > MAX_REQUEST_BODY_BYTES:
                return None
            chunks.append(chunk)
        return b"".join(chunks)

    async def _find_refusal(self, calls: Iterable[ToolCall]) -> str | None:
        """Ask Veto about each call, and say why the first one it refuses can't run."""
        veto, _ = self._require_runtime()
        for name, arguments in calls:
            if self._only_records and not isinstance(arguments, dict):
                self._warn(f"[veto intercept] {describe_call_problem(name, arguments)}")
                arguments = {}
            try:
                result = await veto.guard(name, arguments)
            except Exception as exc:
                self._error(f"[veto intercept] Unexpected guard error: {exc}")
                return "Tool call validation failed"

            if result.decision != "allow":
                return result.reason or f"Tool call '{name}' blocked"
        return None

    @classmethod
    def _asks_for_tools(cls, body: Any) -> bool:
        """Say whether a request can get tool calls back. A stored prompt or assistant can bring its own tools."""
        if not isinstance(body, dict):
            return False
        requests = body.get("requests")
        return (
            bool(body.get("tools") or body.get("functions"))
            or isinstance(body.get("prompt"), dict)
            or isinstance(body.get("assistant_id"), str)
            or isinstance(requests, list)
            and any(cls._asks_for_tools(item.get("params")) for item in requests if isinstance(item, dict))
        )

    @staticmethod
    def _refuse_request(reason: str) -> web.Response:
        """Answer in the error format that both the OpenAI and the Anthropic packages show."""
        error = {"type": "invalid_request_error", "message": f"[BLOCKED by veto] {reason}"}
        return web.json_response({"type": "error", "error": error}, status=400)

    def _describe_over_limit(self) -> str:
        return (
            "veto intercept can't check this answer, because it's over the limit of "
            f"{self.config.max_buffer_bytes} bytes. Raise it with max_buffer_bytes."
        )

    async def _proxy_passthrough(
        self,
        request: web.Request,
        upstream: ClientResponse,
    ) -> web.StreamResponse:
        response = web.StreamResponse(
            status=upstream.status,
            headers=self._sanitize_response_headers(upstream.headers, streaming=False),
        )
        await response.prepare(request)
        async for chunk in upstream.content.iter_chunked(65536):
            await response.write(chunk)
        await response.write_eof()
        return response

    def _answer(self, upstream: ClientResponse, body: bytes, status: int | None = None) -> web.Response:
        """Answer with the provider's headers and a body that can have another length."""
        headers = self._sanitize_response_headers(upstream.headers, streaming=False, content_length=len(body))
        return web.Response(status=status or upstream.status, headers=headers, body=body)

    async def _intercept_non_stream_response(
        self,
        upstream: ClientResponse,
        start: bytes,
        fmt: ResolvedProxyFormat,
    ) -> web.Response:
        body = start + await upstream.content.read()
        try:
            parsed = json.loads(body.decode("utf-8-sig", errors="replace"))
        except json.JSONDecodeError:
            # An error page or an empty answer doesn't have to be JSON.
            if not body or upstream.status >= 400 or self._only_records:
                return self._answer(upstream, body)
            return self._refuse_request("veto intercept can't check this answer, because it isn't JSON it can read.")

        answer = parsed if isinstance(parsed, dict) else {}
        is_anthropic = fmt == "anthropic"
        refusal = await self._find_refusal(
            _list_anthropic_calls(answer) if is_anthropic else _list_openai_calls(answer)
        )
        if refusal is None:
            return self._answer(upstream, body)
        block = _block_anthropic_message if is_anthropic else _block_openai_answer
        return self._answer(upstream, json.dumps(block(answer, refusal)).encode("utf-8"), status=200)

    async def _start_stream(self, request: web.Request, upstream: ClientResponse) -> web.StreamResponse:
        response = web.StreamResponse(
            status=upstream.status,
            headers=self._sanitize_response_headers(upstream.headers, streaming=True),
        )
        await response.prepare(request)
        return response

    async def _check_batch_result(self, line: str) -> str:
        """Return what the client may see of one result of an Anthropic batch."""
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            return line
        result = entry.get("result") if isinstance(entry, dict) else None
        if not isinstance(result, dict) or not isinstance(result.get("message"), dict):
            return line
        message = result["message"]
        refusal = await self._find_refusal(_list_anthropic_calls(message))
        if refusal is None:
            return line
        return json.dumps({**entry, "result": {**result, "message": _block_anthropic_message(message, refusal)}})

    async def _intercept_anthropic_batch_results(
        self,
        request: web.Request,
        upstream: ClientResponse,
    ) -> web.StreamResponse:
        """Check the results of an Anthropic batch, which come as one JSON object on each line."""
        response = await self._start_stream(request, upstream)
        async for line in read_lines(b"", upstream.content):
            await response.write(f"{await self._check_batch_result(line)}\n".encode("utf-8"))
        await response.write_eof()
        return response

    async def _intercept_openai_sse_stream(
        self,
        request: web.Request,
        upstream: ClientResponse,
        start: bytes,
    ) -> web.StreamResponse:
        response = await self._start_stream(request, upstream)
        stream = _HeldStream(self, response, synth_blocked_event)
        pending: dict[int, PendingToolCall] = {}
        finished_choices: set[int] = set()

        async def settle() -> None:
            calls = [finalize_tool_call(call) for call in list_pending_calls(pending, "arguments_raw")]
            pending.clear()
            await stream.settle([(call["name"], call["arguments"]) for call in calls])

        async for lines, text in read_events(start, upstream.content):
            if stream.mode == "blocked":
                continue

            parsed = parse_sse_line(f"data: {read_event_data(lines)}")
            if stream.mode == "passthrough" and not parsed.has_tool_calls:
                await stream.send(text)
                continue

            if parsed.data is not None:
                merge_tool_call_deltas(pending, parsed.data)
            finished_choices.update(parsed.finished_choices)
            # Some providers end a tool call without finish_reason "tool_calls".
            is_finished = parsed.done or (
                parsed.finish_reason_tool_calls
                and all(call.choice in finished_choices for call in pending.values())
            )
            if await stream.hold(text) and is_finished:
                await settle()

        if stream.mode == "buffer":
            await settle()
        await response.write_eof()
        return response

    async def _intercept_anthropic_sse_stream(
        self,
        request: web.Request,
        upstream: ClientResponse,
        start: bytes,
    ) -> web.StreamResponse:
        response = await self._start_stream(request, upstream)
        first_index = 0
        stream = _HeldStream(self, response, lambda reason: synth_anthropic_blocked_event(reason, first_index))
        pending: dict[int, AnthropicPendingToolUse] = {}

        async def settle() -> None:
            calls = [finalize_anthropic_tool_use(call) for call in list_pending_calls(pending, "input_raw")]
            pending.clear()
            await stream.settle([(call["name"], call["arguments"]) for call in calls])

        async for lines, text in read_events(start, upstream.content):
            if stream.mode == "blocked":
                continue

            parsed = parse_anthropic_sse_lines(lines)
            if stream.mode == "passthrough" and not parsed.has_tool_use:
                await stream.send(text)
                continue

            if parsed.data is not None and parsed.event_type is not None:
                index = parsed.data.get("index")
                if stream.mode == "passthrough" and isinstance(index, int):
                    first_index = index
                merge_anthropic_tool_use_delta(pending, parsed.data, parsed.event_type)
            if await stream.hold(text) and parsed.message_stop:
                await settle()

        if stream.mode == "buffer":
            await settle()
        await response.write_eof()
        return response

    async def _handle_request(self, request: web.Request) -> web.StreamResponse | web.Response:
        if not await self._track_request_start():
            return web.Response(status=503, text="Proxy server is shutting down", content_type="text/plain")

        _, session = self._require_runtime()
        try:
            fmt = self._resolve_format()
            is_intercept_target = self._is_intercept_target(request.path, fmt)

            body = await self._read_request_body(request)
            if body is None:
                return web.Response(status=413, text="Request body too large", content_type="text/plain")

            parsed_body: dict[str, Any] | None = None
            try:
                loaded = json.loads(body.decode("utf-8"))
                is_unreadable = False
                if isinstance(loaded, dict):
                    parsed_body = loaded
            except (UnicodeDecodeError, json.JSONDecodeError):
                is_unreadable = bool(body) and not UPLOAD_CONTENT_TYPE.match(request.content_type)

            if not is_intercept_target and (is_unreadable or self._asks_for_tools(parsed_body)):
                checked = "/v1/messages" if fmt == "anthropic" else "/chat/completions"
                problem = f"veto intercept can't check tool calls from {request.path}, only from {checked}."
                if is_unreadable:
                    problem += (
                        " It can't tell whether this request asks for any, "
                        "because the request isn't JSON it can read."
                    )
                if not self._only_records:
                    return self._refuse_request(problem)
                self._warn(f"[veto intercept] {problem}")

            upstream_url = self._build_upstream_url(request)
            upstream_headers = self._build_upstream_headers(
                request,
                len(body),
                intercepting=is_intercept_target,
            )

            async with session.request(
                method=request.method,
                url=upstream_url,
                data=body,
                headers=upstream_headers,
                allow_redirects=False,
            ) as upstream:
                encoding = upstream.headers.get("Content-Encoding", "identity")
                if is_intercept_target and encoding != "identity":
                    problem = f"veto intercept can't check this answer, because the provider compressed it ({encoding})."
                    if not self._only_records:
                        return self._refuse_request(problem)
                    self._warn(f"[veto intercept] {problem}")

                if not is_intercept_target or encoding != "identity":
                    return await self._proxy_passthrough(request, upstream)

                if fmt == "anthropic" and request.path.rstrip("/").endswith("/results"):
                    return await self._intercept_anthropic_batch_results(request, upstream)

                # How an answer starts tells more than its label and the request do: some providers
                # answer a stream request with plain JSON, and some label a stream as JSON.
                start = await _read_start(upstream.content)
                is_json = _skip_blanks(start)[:1] in (b"{", b"[")
                is_stream = not is_json and (
                    (parsed_body is not None and parsed_body.get("stream") is True)
                    or "text/event-stream" in upstream.headers.get("Content-Type", "")
                )
                if not is_stream:
                    return await self._intercept_non_stream_response(upstream, start, fmt)
                if fmt == "anthropic":
                    return await self._intercept_anthropic_sse_stream(request, upstream, start)
                return await self._intercept_openai_sse_stream(request, upstream, start)
        except ClientConnectionError as exc:
            self._error(f"[veto intercept] Upstream connection error: {exc}")
            return web.Response(status=502, text="Bad Gateway", content_type="text/plain")
        except Exception as exc:
            self._error(f"[veto intercept] Internal proxy error: {exc}")
            return web.Response(status=500, text="Internal proxy error", content_type="text/plain")
        finally:
            self._track_request_finish()


def _skip_blanks(start: bytes) -> bytes:
    return start.removeprefix(codecs.BOM_UTF8).lstrip()


async def _read_start(content: aiohttp.StreamReader) -> bytes:
    """Read an answer up to the first piece that has more than blanks and a byte order mark."""
    start = await content.readany()
    while not content.at_eof() and (codecs.BOM_UTF8.startswith(start) or not _skip_blanks(start)):
        start += await content.readany()
    return start


class _HeldStream:
    """Holds back the part of a stream that has tool calls until Veto has checked them."""

    def __init__(
        self,
        proxy: ProxyServer,
        response: web.StreamResponse,
        describe_block: Callable[[str], str],
    ) -> None:
        self.mode: Literal["passthrough", "buffer", "blocked"] = "passthrough"
        self._proxy = proxy
        self._response = response
        self._describe_block = describe_block
        self._held: list[str] = []
        self._held_bytes = 0

    async def send(self, text: str) -> None:
        await self._response.write(text.encode("utf-8"))

    async def hold(self, text: str) -> bool:
        """Keep text back, or return False when that goes over the limit and blocks the stream."""
        self.mode = "buffer"
        self._held.append(text)
        self._held_bytes += len(text.encode("utf-8"))
        if self._held_bytes <= self._proxy.config.max_buffer_bytes:
            return True
        self._proxy._warn("[veto intercept] Buffer limit exceeded — blocking stream")
        await self._block(self._proxy._describe_over_limit())
        return False

    async def settle(self, calls: list[ToolCall]) -> None:
        """Check the calls that are held back, then let them through or block them."""
        refusal = await self._proxy._find_refusal(calls)
        if refusal is not None:
            await self._block(refusal)
            return
        for text in self._held:
            await self.send(text)
        self._held = []
        self._held_bytes = 0
        self.mode = "passthrough"

    async def _block(self, reason: str) -> None:
        self._held = []
        self.mode = "blocked"
        await self.send(self._describe_block(reason))


async def start_proxy_server(config: ProxyConfig) -> ProxyServer:
    return await ProxyServer(config).start()
