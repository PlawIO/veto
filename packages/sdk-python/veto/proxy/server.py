"""
Aiohttp-based Veto intercept proxy.
"""

from __future__ import annotations

import asyncio
import codecs
import json
from collections.abc import Iterable
from typing import Any

import aiohttp
from aiohttp import ClientConnectionError, ClientResponse, web
from yarl import URL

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
    list_tool_calls,
    merge_tool_call_deltas,
    parse_sse_line,
    synth_blocked_event,
)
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
        if fmt == "anthropic":
            return path == "/v1/messages"
        return path.endswith("/chat/completions")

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

    async def _find_refusal(self, calls: Iterable[tuple[Any, Any]]) -> str | None:
        """Ask Veto about each call, and say why the first one it refuses can't run."""
        veto, _ = self._require_runtime()
        for name, arguments in calls:
            try:
                result = await veto.guard(name, arguments)
            except Exception as exc:
                self._error(f"[veto intercept] Unexpected guard error: {exc}")
                return "Tool call validation failed"

            if result.decision != "allow":
                return result.reason or f"Tool call '{name}' blocked"
        return None

    @staticmethod
    def _asks_for_tools(body: dict[str, Any] | None) -> bool:
        """Say whether a request can get tool calls back. A stored prompt can bring its own tools."""
        if body is None:
            return False
        return bool(body.get("tools") or body.get("functions")) or isinstance(body.get("prompt"), dict)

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

    async def _intercept_openai_non_stream_response(
        self,
        upstream: ClientResponse,
    ) -> web.Response:
        raw_body = await upstream.read()
        response_body = raw_body.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(response_body)
        except json.JSONDecodeError:
            return web.Response(
                status=upstream.status,
                headers=self._sanitize_response_headers(
                    upstream.headers,
                    streaming=False,
                    content_length=len(raw_body),
                ),
                body=raw_body,
            )

        choices = parsed.get("choices") if isinstance(parsed, dict) else None
        refusal = await self._find_refusal(
            (call.name, {"input": call.input} if call.is_custom else read_tool_arguments(call.input))
            for choice in (choices if isinstance(choices, list) else [])
            if isinstance(choice, dict)
            for call in list_tool_calls(choice.get("message"))
        )

        if refusal is not None:
            blocked_response = {
                **parsed,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": f"[BLOCKED by veto] {refusal}",
                        },
                        "finish_reason": "stop",
                    }
                ],
            }
            body = json.dumps(blocked_response).encode("utf-8")
            return web.Response(
                status=200,
                headers=self._sanitize_response_headers(
                    upstream.headers,
                    streaming=False,
                    content_length=len(body),
                ),
                body=body,
            )

        return web.Response(
            status=upstream.status,
            headers=self._sanitize_response_headers(
                upstream.headers,
                streaming=False,
                content_length=len(raw_body),
            ),
            body=raw_body,
        )

    async def _intercept_anthropic_non_stream_response(
        self,
        upstream: ClientResponse,
    ) -> web.Response:
        raw_body = await upstream.read()
        response_body = raw_body.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(response_body)
        except json.JSONDecodeError:
            return web.Response(
                status=upstream.status,
                headers=self._sanitize_response_headers(
                    upstream.headers,
                    streaming=False,
                    content_length=len(raw_body),
                ),
                body=raw_body,
            )

        content = parsed.get("content") if isinstance(parsed, dict) else None
        refusal = await self._find_refusal(
            (block.get("name"), read_tool_arguments(block.get("input")))
            for block in (content if isinstance(content, list) else [])
            if isinstance(block, dict) and block.get("type") == "tool_use"
        )

        if refusal is not None:
            blocked_response = {
                **parsed,
                "content": [{"type": "text", "text": f"[BLOCKED by veto] {refusal}"}],
                "stop_reason": "end_turn",
            }
            body = json.dumps(blocked_response).encode("utf-8")
            return web.Response(
                status=200,
                headers=self._sanitize_response_headers(
                    upstream.headers,
                    streaming=False,
                    content_length=len(body),
                ),
                body=body,
            )

        return web.Response(
            status=upstream.status,
            headers=self._sanitize_response_headers(
                upstream.headers,
                streaming=False,
                content_length=len(raw_body),
            ),
            body=raw_body,
        )

    async def _intercept_openai_sse_stream(
        self,
        request: web.Request,
        upstream: ClientResponse,
    ) -> web.StreamResponse:
        response = web.StreamResponse(
            status=upstream.status,
            headers=self._sanitize_response_headers(upstream.headers, streaming=True),
        )
        await response.prepare(request)

        decoder = codecs.getincrementaldecoder("utf-8")()
        partial = ""
        pending_tool_calls: dict[int, PendingToolCall] = {}
        buffered_lines: list[str] = []
        buffered_bytes = 0
        mode = "passthrough"

        async def write_line(line: str) -> None:
            await response.write((line + "\n").encode("utf-8"))

        async def flush_buffer() -> None:
            nonlocal buffered_lines, buffered_bytes
            for line in buffered_lines:
                await write_line(line)
            buffered_lines = []
            buffered_bytes = 0

        async def block_stream(reason: str) -> None:
            nonlocal mode, buffered_lines, buffered_bytes
            buffered_lines = []
            buffered_bytes = 0
            mode = "blocked"
            await response.write(synth_blocked_event(reason).encode("utf-8"))

        async def settle() -> bool:
            """Check the calls that are held back, and return whether they were let through."""
            nonlocal mode
            calls = [finalize_tool_call(tool_call) for tool_call in pending_tool_calls.values()]
            pending_tool_calls.clear()
            refusal = await self._find_refusal((call["name"], call["arguments"]) for call in calls)
            if refusal is not None:
                await block_stream(refusal)
                return False
            await flush_buffer()
            mode = "passthrough"
            return True

        async def process_line(raw_line: str) -> None:
            nonlocal mode, buffered_bytes, buffered_lines
            line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
            parsed = parse_sse_line(line)

            if mode == "blocked":
                return

            if parsed.done:
                # Some providers end a tool call without finish_reason "tool_calls".
                if mode != "buffer" or await settle():
                    await response.write(b"data: [DONE]\n\n")
                return

            if mode == "overflow":
                await write_line(line)
                return

            if mode == "passthrough":
                if parsed.has_tool_calls:
                    mode = "buffer"
                else:
                    await write_line(line)
                    return

            if parsed.data is not None:
                merge_tool_call_deltas(pending_tool_calls, parsed.data)

            buffered_lines.append(line)
            buffered_bytes += len(line.encode("utf-8"))

            if buffered_bytes > self.config.max_buffer_bytes:
                self._warn("[veto intercept] Buffer limit exceeded — blocking stream")
                await block_stream(self._describe_over_limit())
                return

            if parsed.finish_reason_tool_calls:
                await settle()

        async for raw_chunk in upstream.content.iter_chunked(65536):
            partial += decoder.decode(raw_chunk)
            lines = partial.split("\n")
            partial = lines.pop() if lines else ""

            for raw_line in lines:
                await process_line(raw_line)

        partial += decoder.decode(b"", final=True)
        if partial:
            await process_line(partial)

        if mode == "buffer":
            await settle()

        await response.write_eof()
        return response

    async def _intercept_anthropic_sse_stream(
        self,
        request: web.Request,
        upstream: ClientResponse,
    ) -> web.StreamResponse:
        response = web.StreamResponse(
            status=upstream.status,
            headers=self._sanitize_response_headers(upstream.headers, streaming=True),
        )
        await response.prepare(request)

        decoder = codecs.getincrementaldecoder("utf-8")()
        partial = ""
        pending_tool_uses: dict[int, AnthropicPendingToolUse] = {}
        buffered_chunks: list[str] = []
        buffered_bytes = 0
        mode = "passthrough"
        tool_use_indexes: set[int] = set()
        first_index = 0
        event_line_buffer: list[str] = []

        async def flush_buffer() -> None:
            nonlocal buffered_chunks, buffered_bytes
            for chunk in buffered_chunks:
                await response.write(chunk.encode("utf-8"))
            buffered_chunks = []
            buffered_bytes = 0

        async def block_stream(reason: str) -> None:
            nonlocal mode, buffered_chunks, buffered_bytes
            buffered_chunks = []
            buffered_bytes = 0
            mode = "blocked"
            await response.write(synth_anthropic_blocked_event(reason, first_index).encode("utf-8"))

        async def settle() -> None:
            """Check the calls that are held back, then let them through or block them."""
            nonlocal mode
            calls = [finalize_anthropic_tool_use(tool_use) for tool_use in pending_tool_uses.values()]
            pending_tool_uses.clear()
            tool_use_indexes.clear()
            refusal = await self._find_refusal((call["name"], call["arguments"]) for call in calls)
            if refusal is not None:
                await block_stream(refusal)
                return
            await flush_buffer()
            mode = "passthrough"

        async def process_event_lines(lines: list[str]) -> None:
            nonlocal mode, buffered_bytes, buffered_chunks, event_line_buffer, first_index
            if not lines:
                if mode == "passthrough":
                    await response.write(b"\n")
                return

            if mode == "blocked":
                return

            sse_block = "\n".join(lines) + "\n\n"
            parsed = parse_anthropic_sse_lines(lines)

            if parsed.event_type == "content_block_start" and parsed.data is not None:
                block = parsed.data.get("content_block")
                index = parsed.data.get("index")
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and isinstance(index, int)
                ):
                    tool_use_indexes.add(index)

            event_index = parsed.data.get("index") if isinstance(parsed.data, dict) else None
            is_tool_use_event = parsed.has_tool_use or (
                parsed.tool_use_stop
                and isinstance(event_index, int)
                and event_index in tool_use_indexes
            )

            if mode == "overflow":
                await response.write(sse_block.encode("utf-8"))
                return

            if mode == "passthrough":
                if is_tool_use_event:
                    mode = "buffer"
                    first_index = event_index if isinstance(event_index, int) else 0
                else:
                    await response.write(sse_block.encode("utf-8"))
                    return

            if parsed.data is not None and parsed.event_type is not None:
                merge_anthropic_tool_use_delta(
                    pending_tool_uses,
                    parsed.data,
                    parsed.event_type,
                )

            buffered_chunks.append(sse_block)
            buffered_bytes += len(sse_block.encode("utf-8"))

            if buffered_bytes > self.config.max_buffer_bytes:
                self._warn("[veto intercept] Buffer limit exceeded — blocking stream")
                await block_stream(self._describe_over_limit())
                return

            if parsed.message_stop:
                await settle()

        async for raw_chunk in upstream.content.iter_chunked(65536):
            partial += decoder.decode(raw_chunk)
            lines = partial.split("\n")
            partial = lines.pop() if lines else ""

            for raw_line in lines:
                line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
                if line != "":
                    event_line_buffer.append(line)
                    continue

                await process_event_lines(event_line_buffer)
                event_line_buffer = []

        partial += decoder.decode(b"", final=True)
        if partial:
            event_line_buffer.append(partial[:-1] if partial.endswith("\r") else partial)
        if event_line_buffer:
            await process_event_lines(event_line_buffer)
            event_line_buffer = []

        if mode == "buffer":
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
                if isinstance(loaded, dict):
                    parsed_body = loaded
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed_body = None

            if not is_intercept_target and self._asks_for_tools(parsed_body):
                checked = "/v1/messages" if fmt == "anthropic" else "/chat/completions"
                problem = f"veto intercept can't check tool calls from {request.path}, only from {checked}."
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

                is_stream = (
                    parsed_body is not None and parsed_body.get("stream") is True
                ) or "text/event-stream" in upstream.headers.get("Content-Type", "")
                if fmt == "anthropic":
                    if is_stream:
                        return await self._intercept_anthropic_sse_stream(request, upstream)
                    return await self._intercept_anthropic_non_stream_response(upstream)

                if is_stream:
                    return await self._intercept_openai_sse_stream(request, upstream)
                return await self._intercept_openai_non_stream_response(upstream)
        except ClientConnectionError as exc:
            self._error(f"[veto intercept] Upstream connection error: {exc}")
            return web.Response(status=502, text="Bad Gateway", content_type="text/plain")
        except Exception as exc:
            self._error(f"[veto intercept] Internal proxy error: {exc}")
            return web.Response(status=500, text="Internal proxy error", content_type="text/plain")
        finally:
            self._track_request_finish()


async def start_proxy_server(config: ProxyConfig) -> ProxyServer:
    return await ProxyServer(config).start()
