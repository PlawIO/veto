"""Answers that carry a tool call in a way the proxy could miss.

Each case sends a $12,000 transfer, which a rule blocks, and a $10 one.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

import aiohttp
import pytest
from aiohttp import web

from veto.proxy import ProxyConfig, start_proxy_server

TOOLS = [{"type": "function", "name": "transfer_funds"}]
CHAT = "/v1/chat/completions"
MESSAGES = "/v1/messages"
UNREADABLE = '{"amount": 12000, "note": "a\nb"}'

RULES = """\
version: "1.0"
rules:
  - id: block-large-transfers
    name: Block transfers over $1,000
    action: block
    tools: [transfer_funds]
    conditions:
      - field: arguments.amount
        operator: greater_than
        value: 1000
  - id: block-shell
    name: Block deleting files
    action: block
    tools: [shell]
    conditions:
      - field: arguments.input
        operator: contains
        value: rm -rf
"""


class Proxy:
    """Sends one request through the proxy to a provider that gives a fixed answer."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.reached_provider = False

    def _write_project(self, mode: str) -> str:
        config_dir = self.root / mode
        (config_dir / "rules").mkdir(parents=True, exist_ok=True)
        (config_dir / "veto.config.yaml").write_text(
            f'version: "1.0"\nmode: {mode}\nvalidation:\n  mode: local\nlogging:\n  level: silent\n'
        )
        (config_dir / "rules" / "rules.yaml").write_text(RULES)
        return str(config_dir)

    async def ask(
        self,
        answer: str,
        *,
        stream: bool = False,
        path: str = CHAT,
        body: Optional[dict[str, Any]] = None,
        mode: str = "strict",
        headers: Optional[dict[str, str]] = None,
    ) -> tuple[int, str]:
        async def provide(_request: web.Request) -> web.Response:
            self.reached_provider = True
            content_type = "text/event-stream" if stream else "application/json"
            return web.Response(body=answer.encode(), headers={"Content-Type": content_type, **(headers or {})})

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", provide)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        server = await start_proxy_server(
            ProxyConfig(
                port=0,
                target=f"http://127.0.0.1:{port}",
                max_buffer_bytes=1024 * 1024,
                config_dir=self._write_project(mode),
                format="anthropic" if path == MESSAGES else "openai",
            )
        )
        try:
            request = {"stream": stream, "messages": [], "tools": TOOLS} if body is None else body
            async with aiohttp.ClientSession(auto_decompress=False) as session:
                async with session.post(f"http://127.0.0.1:{server.port}{path}", json=request) as response:
                    return response.status, await response.text()
        finally:
            await server.stop()
            await runner.cleanup()


@pytest.fixture
def proxy(tmp_path: Path) -> Proxy:
    return Proxy(tmp_path)


def events(*items: Any) -> str:
    return "".join(f"data: {item if isinstance(item, str) else json.dumps(item)}\n\n" for item in items)


def delta(piece: dict[str, Any], finish_reason: Optional[str] = None) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": piece, "finish_reason": finish_reason}]}


START = delta({"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "transfer_funds", "arguments": ""}}]})


def piece(text: str) -> dict[str, Any]:
    return delta({"tool_calls": [{"index": 0, "function": {"arguments": text}}]})


def message(**fields: Any) -> str:
    return json.dumps({"choices": [{"index": 0, "message": {"role": "assistant", "content": None, **fields}}]})


def call(arguments: Any) -> dict[str, Any]:
    return {"id": "call_1", "type": "function", "function": {"name": "transfer_funds", "arguments": arguments}}


def claude_events(*items: dict[str, Any]) -> str:
    return "".join(f"event: {item['type']}\ndata: {json.dumps(item)}\n\n" for item in items)


def claude_start(tool_input: Any, index: int = 0) -> dict[str, Any]:
    block = {"type": "tool_use", "id": "toolu_1", "name": "transfer_funds", "input": tool_input}
    return {"type": "content_block_start", "index": index, "content_block": block}


def claude_input(text: str) -> dict[str, Any]:
    delta_ = {"type": "input_json_delta", "partial_json": text}
    return {"type": "content_block_delta", "index": 0, "delta": delta_}


STOP = {"type": "message_stop"}

CASES: dict[str, tuple[Callable[[str], str], dict[str, Any]]] = {
    'finishes with "stop"': (lambda text: events(START, piece(text), delta({}, "stop"), "[DONE]"), {"stream": True}),
    "just ends": (lambda text: events(START, piece(text)), {"stream": True}),
    'no space after "data:"': (
        lambda text: events(START, piece(text), delta({}, "tool_calls"), "[DONE]").replace("data: ", "data:"),
        {"stream": True},
    ),
    "older function_call stream": (
        lambda text: events(
            delta({"function_call": {"name": "transfer_funds", "arguments": ""}}),
            delta({"function_call": {"arguments": text}}),
            "[DONE]",
        ),
        {"stream": True},
    ),
    "a stream nobody asked for": (
        lambda text: events(START, piece(text), "[DONE]"),
        {"stream": True, "body": {"messages": [], "tools": TOOLS}},
    ),
    "arguments as an object": (lambda text: message(tool_calls=[call(json.loads(text))]), {}),
    "older function_call": (
        lambda text: message(function_call={"name": "transfer_funds", "arguments": text}),
        {},
    ),
    "Claude input at the start": (
        lambda text: claude_events(claude_start(json.loads(text)), STOP),
        {"stream": True, "path": MESSAGES},
    ),
}


@pytest.mark.parametrize("name", CASES)
async def test_checks_every_way_a_call_arrives(proxy: Proxy, name: str) -> None:
    build, options = CASES[name]

    _, blocked = await proxy.ask(build('{"amount":12000}'), **options)
    assert "[BLOCKED by veto]" in blocked
    assert "12000" not in blocked

    _, allowed = await proxy.ask(build('{"amount":10}'), **options)
    assert "transfer_funds" in allowed
    assert "[BLOCKED by veto]" not in allowed


@pytest.mark.parametrize(
    ("answer", "options"),
    [
        (events(START, piece(UNREADABLE), delta({}, "tool_calls"), "[DONE]"), {"stream": True}),
        (message(tool_calls=[call(UNREADABLE)]), {}),
        (claude_events(claude_start({}), claude_input(UNREADABLE), STOP), {"stream": True, "path": MESSAGES}),
    ],
    ids=["OpenAI stream", "OpenAI", "Claude stream"],
)
async def test_blocks_arguments_it_cannot_read(proxy: Proxy, answer: str, options: dict[str, Any]) -> None:
    _, text = await proxy.ask(answer, **options)
    assert "its arguments are text instead of a dict" in text
    assert "12000" not in text


@pytest.mark.parametrize("stream", [False, True])
async def test_checks_custom_tools_which_take_plain_text(proxy: Proxy, stream: bool) -> None:
    def build(text: str) -> str:
        custom = [{"index": 0, "id": "call_1", "type": "custom", "custom": {"name": "shell", "input": text}}]
        return events(delta({"tool_calls": custom}), "[DONE]") if stream else message(tool_calls=custom)

    assert "[BLOCKED by veto]" in (await proxy.ask(build("rm -rf /"), stream=stream))[1]
    assert "[BLOCKED by veto]" not in (await proxy.ask(build("ls"), stream=stream))[1]


async def test_puts_the_reason_after_the_blocks_a_claude_client_already_has(proxy: Proxy) -> None:
    thinking = {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}
    answer = claude_events(thinking, claude_start({"amount": 12000}, 1), STOP)
    _, text = await proxy.ask(answer, stream=True, path=MESSAGES)
    assert '"index":1,"delta":{"type":"text_delta","text":"[BLOCKED by veto]' in text
    assert '{"type":"message_stop"}' in text


async def test_refuses_an_answer_the_provider_compressed_anyway(proxy: Proxy) -> None:
    answer = message(tool_calls=[call('{"amount":12000}')])
    headers = {"Content-Encoding": "x-unknown"}
    status, text = await proxy.ask(answer, headers=headers)
    assert status == 400
    assert "the provider compressed it (x-unknown)" in text
    assert (await proxy.ask(answer, headers=headers, mode="log"))[0] == 200


@pytest.mark.parametrize("extra", [{"tools": TOOLS}, {"prompt": {"id": "pmpt_1"}}], ids=["tools", "stored prompt"])
async def test_refuses_endpoints_it_cannot_check(proxy: Proxy, extra: dict[str, Any]) -> None:
    status, text = await proxy.ask("{}", path="/v1/responses", body={"input": "hi", **extra})
    assert status == 400
    assert not proxy.reached_provider
    assert json.loads(text)["error"]["message"] == (
        "[BLOCKED by veto] veto intercept can't check tool calls from /v1/responses, only from /chat/completions."
    )


async def test_passes_on_what_has_no_tools_and_everything_in_log_mode(proxy: Proxy) -> None:
    assert await proxy.ask('{"data":[]}', path="/v1/embeddings", body={"input": "hi"}) == (200, '{"data":[]}')
    body = {"input": "hi", "tools": TOOLS}
    assert (await proxy.ask('{"output":[]}', path="/v1/responses", body=body, mode="log"))[0] == 200
