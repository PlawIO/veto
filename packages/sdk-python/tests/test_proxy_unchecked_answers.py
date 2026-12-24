"""Answers that carry a tool call in a way the proxy could miss.

Each case sends a $12,000 transfer, which a rule blocks, and a $10 one.
"""

from __future__ import annotations

import asyncio
import codecs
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

    def _write_project(self, mode: str, rules: str) -> str:
        config_dir = self.root / mode
        (config_dir / "rules").mkdir(parents=True, exist_ok=True)
        (config_dir / "veto.config.yaml").write_text(
            f'version: "1.0"\nmode: {mode}\nvalidation:\n  mode: local\nlogging:\n  level: silent\n'
        )
        (config_dir / "rules" / "rules.yaml").write_text(rules)
        return str(config_dir)

    async def ask(
        self,
        answer: str,
        *,
        stream: bool = False,
        path: str = CHAT,
        body: Optional[dict[str, Any]] = None,
        mode: str = "strict",
        rules: str = RULES,
        headers: Optional[dict[str, str]] = None,
        status: int = 200,
        raw: Optional[tuple[bytes, dict[str, str]]] = None,
        before: tuple[bytes, ...] = (),
    ) -> tuple[int, str]:
        async def provide(request: web.Request) -> web.StreamResponse:
            self.reached_provider = True
            content_type = "text/event-stream" if stream else "application/json"
            answer_headers = {"Content-Type": content_type, **(headers or {})}
            if not before:
                return web.Response(status=status, body=answer.encode(), headers=answer_headers)
            response = web.StreamResponse(status=status, headers=answer_headers)
            await response.prepare(request)
            for part in (*before, answer.encode()):
                await response.write(part)
                await asyncio.sleep(0.02)
            return response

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
                config_dir=self._write_project(mode, rules),
                format="anthropic" if path.startswith(MESSAGES) else "openai",
            )
        )
        try:
            request = {"stream": stream, "messages": [], "tools": TOOLS} if body is None else body
            content = {"json": request} if raw is None else {"data": raw[0], "headers": raw[1]}
            async with aiohttp.ClientSession(auto_decompress=False) as session:
                async with session.post(f"http://127.0.0.1:{server.port}{path}", **content) as response:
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


def whole_call(name: str, text: str, choice: int = 0, **fields: Any) -> dict[str, Any]:
    """One piece of a streamed answer that holds a whole call."""
    tool_call = {"type": "function", "function": {"name": name, "arguments": text}, **fields}
    return {"choices": [{"index": choice, "delta": {"tool_calls": [tool_call]}}]}


def finish(choice: int = 0) -> dict[str, Any]:
    return {"choices": [{"index": choice, "delta": {}, "finish_reason": "tool_calls"}]}


def plain_stream(text: str) -> str:
    return events(START, piece(text), finish(), "[DONE]")


def over_several_lines(item: dict[str, Any]) -> str:
    return "".join(f"data: {line}\n" for line in json.dumps(item, indent=1).split("\n")) + "\n"


def claude_answer(text: str) -> dict[str, Any]:
    block = {"type": "tool_use", "id": "toolu_1", "name": "transfer_funds", "input": json.loads(text)}
    return {"type": "message", "content": [block], "stop_reason": "tool_use"}


def batch_result(name: str, text: str) -> str:
    return json.dumps({"custom_id": name, "result": {"type": "succeeded", "message": claude_answer(text)}})


STREAM_REQUEST = {"stream": True, "messages": [], "tools": TOOLS}
BATCHES = f"{MESSAGES}/batches"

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
    "second answer, after one without arguments": (
        lambda text: events(
            whole_call("get_time", "", index=0, id="a"),
            whole_call("transfer_funds", text, 1, index=0, id="b"),
            finish(0),
            finish(1),
            "[DONE]",
        ),
        {"stream": True},
    ),
    "second answer, after the first has finished": (
        lambda text: events(
            whole_call("get_time", "{}", index=0, id="a"),
            finish(0),
            whole_call("transfer_funds", text, 1, index=0, id="b"),
            finish(1),
            "[DONE]",
        ),
        {"stream": True},
    ),
    "second of two calls without numbers": (
        lambda text: events(
            whole_call("get_time", "", id="a"), whole_call("transfer_funds", text, id="b"), finish(), "[DONE]"
        ),
        {"stream": True},
    ),
    "second of two calls that share a number": (
        lambda text: events(
            whole_call("transfer_funds", '{"amount":5}', index=0, id="a"),
            whole_call("transfer_funds", text, index=0, id="b"),
            finish(),
            "[DONE]",
        ),
        {"stream": True},
    ),
    'Claude without "event:" lines': (
        lambda text: events(claude_start({}), claude_input(text), STOP),
        {"stream": True, "path": MESSAGES},
    ),
    "Claude blocks that share a number": (
        lambda text: claude_events(
            claude_start(json.loads(text)),
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "toolu_2", "name": "get_time", "input": {}},
            },
            STOP,
        ),
        {"stream": True, "path": MESSAGES},
    ),
    'event over several "data:" lines': (
        lambda text: over_several_lines(whole_call("transfer_funds", text)) + events("[DONE]"),
        {"stream": True},
    ),
    'Claude event over several "data:" lines': (
        lambda text: "event: content_block_start\n"
        + over_several_lines(claude_start(json.loads(text)))
        + claude_events(STOP),
        {"stream": True, "path": MESSAGES},
    ),
    "no empty lines": (lambda text: plain_stream(text).replace("\n\n", "\n"), {"stream": True}),
    "\\r as line breaks": (lambda text: plain_stream(text).replace("\n", "\r"), {"stream": True}),
    "\\r\\n as line breaks": (lambda text: plain_stream(text).replace("\n", "\r\n"), {"stream": True}),
    "stream with a byte order mark": (
        lambda text: "\ufeff" + events(whole_call("transfer_funds", text), "[DONE]"),
        {"stream": True},
    ),
    "stream labelled as JSON": (plain_stream, {"body": STREAM_REQUEST}),
    "answer with a byte order mark": (lambda text: "\ufeff" + message(tool_calls=[call(text)]), {}),
    "plain answer to a stream request": (
        lambda text: message(tool_calls=[call(text)]),
        {"body": STREAM_REQUEST},
    ),
    "plain answer labelled as a stream": (lambda text: message(tool_calls=[call(text)]), {"stream": True}),
    "plain answer after an empty line": (
        lambda text: message(tool_calls=[call(text)]),
        {"body": STREAM_REQUEST, "before": (b"\n",)},
    ),
    "plain answer labelled as a stream after spaces": (
        lambda text: message(tool_calls=[call(text)]),
        {"stream": True, "before": (b" ", b"\r\n ")},
    ),
    "plain answer after a byte order mark in two pieces": (
        lambda text: message(tool_calls=[call(text)]),
        {"body": STREAM_REQUEST, "before": (codecs.BOM_UTF8[:1], codecs.BOM_UTF8[1:])},
    ),
    "stream after an empty line": (plain_stream, {"stream": True, "before": (b"\n",)}),
    "plain Claude answer to a stream request": (
        lambda text: json.dumps(claude_answer(text)),
        {"path": MESSAGES, "body": STREAM_REQUEST},
    ),
    "path that ends in a slash, no tools listed": (
        lambda text: message(tool_calls=[call(text)]),
        {"path": f"{CHAT}/", "body": {"messages": []}},
    ),
    "results of a Claude batch": (
        lambda text: batch_result("a", text) + "\n",
        {"path": f"{BATCHES}/msgbatch_1/results", "body": {}},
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

    for mode in ("log", "shadow"):
        _, text = await proxy.ask(answer, mode=mode, **options)
        assert "12000" in text
        assert "[BLOCKED by veto]" not in text


@pytest.mark.parametrize("mode", ["log", "shadow"])
async def test_passes_on_every_call_in_log_and_shadow_mode_without_usable_rules(proxy: Proxy, mode: str) -> None:
    answer = message(tool_calls=[call('{"amount":12000}')])
    assert await proxy.ask(answer, mode=mode, rules="rules: []\n") == (200, answer)
    assert "[BLOCKED by veto]" in (await proxy.ask(answer, mode=mode))[1]


@pytest.mark.parametrize("stream", [False, True])
async def test_checks_custom_tools_which_take_plain_text(proxy: Proxy, stream: bool) -> None:
    def build(text: str) -> str:
        custom = [{"index": 0, "id": "call_1", "type": "custom", "custom": {"name": "shell", "input": text}}]
        return events(delta({"tool_calls": custom}), "[DONE]") if stream else message(tool_calls=custom)

    assert "[BLOCKED by veto]" in (await proxy.ask(build("rm -rf /"), stream=stream))[1]
    assert "[BLOCKED by veto]" not in (await proxy.ask(build("ls"), stream=stream))[1]


async def test_checks_a_tool_name_that_comes_in_two_pieces(proxy: Proxy) -> None:
    def build(text: str) -> str:
        first, second = whole_call("transfer_", "", index=0, id="a"), whole_call("funds", text, index=0)
        return events(first, second, finish(), "[DONE]")

    assert "[BLOCKED by veto]" in (await proxy.ask(build('{"amount":12000}'), stream=True))[1]
    assert "[BLOCKED by veto]" not in (await proxy.ask(build('{"amount":10}'), stream=True))[1]


async def test_keeps_the_other_results_of_a_claude_batch(proxy: Proxy) -> None:
    small, large = batch_result("small", '{"amount":10}'), batch_result("large", '{"amount":12000}')
    _, text = await proxy.ask(f"{small}\n{large}\n", path=f"{BATCHES}/msgbatch_1/results", body={})
    first, second = text.splitlines()
    assert first == small
    result = json.loads(second)
    assert result["custom_id"] == "large"
    assert [block["type"] for block in result["result"]["message"]["content"]] == ["text"]
    assert "[BLOCKED by veto]" in result["result"]["message"]["content"][0]["text"]


async def test_refuses_a_claude_batch_with_tools(proxy: Proxy) -> None:
    body = {"requests": [{"custom_id": "a", "params": {"tools": TOOLS}}]}
    status, text = await proxy.ask('{"id":"msgbatch_1"}', path=BATCHES, body=body)
    assert status == 400
    assert not proxy.reached_provider
    assert "can't check tool calls from /v1/messages/batches" in text


@pytest.mark.parametrize(
    ("answer", "options", "expected"),
    [
        (plain_stream('{"amount":12000}'), {}, 400),
        (plain_stream('{"amount":12000}'), {"mode": "log"}, 200),
        ("<h1>Bad gateway</h1>", {"status": 502}, 502),
        ("", {}, 200),
        ('{"error":{"message":"bad key"}}', {"status": 401, "body": STREAM_REQUEST}, 401),
        ("<h1>Bad gateway</h1>", {"status": 502, "body": STREAM_REQUEST}, 502),
        ('{"input_tokens":3}', {"path": f"{MESSAGES}/count_tokens"}, 200),
    ],
    ids=["unreadable", "unreadable, log", "error page", "empty", "error, stream", "error page, stream", "count tokens"],
)
async def test_refuses_only_answers_it_cannot_read(
    proxy: Proxy, answer: str, options: dict[str, Any], expected: int
) -> None:
    status, text = await proxy.ask(answer, **options)
    assert status == expected
    if expected == 400:
        assert "isn't JSON it can read" in text
    else:
        assert text.strip() == answer.strip()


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


@pytest.mark.parametrize(
    "extra",
    [{"tools": TOOLS}, {"prompt": {"id": "pmpt_1"}}, {"assistant_id": "asst_1"}],
    ids=["tools", "stored prompt", "stored assistant"],
)
async def test_refuses_endpoints_it_cannot_check(proxy: Proxy, extra: dict[str, Any]) -> None:
    status, text = await proxy.ask("{}", path="/v1/responses", body={"input": "hi", **extra})
    assert status == 400
    assert not proxy.reached_provider
    assert json.loads(text)["error"]["message"] == (
        "[BLOCKED by veto] veto intercept can't check tool calls from /v1/responses, only from /chat/completions."
    )


async def test_refuses_a_request_it_cannot_read_but_not_an_upload(proxy: Proxy) -> None:
    form = (b"tools=1", {"Content-Type": "application/x-www-form-urlencoded"})
    status, text = await proxy.ask("{}", path="/v1/responses", raw=form)
    assert status == 400
    assert not proxy.reached_provider
    assert "isn't JSON it can read" in text

    upload = (b"--x\r\n\r\nfile\r\n--x--", {"Content-Type": "multipart/form-data; boundary=x"})
    assert await proxy.ask('{"id":"file-1"}', path="/v1/files", raw=upload) == (200, '{"id":"file-1"}')


async def test_passes_on_what_has_no_tools_and_everything_in_log_mode(proxy: Proxy) -> None:
    assert await proxy.ask('{"data":[]}', path="/v1/embeddings", body={"input": "hi"}) == (200, '{"data":[]}')
    body = {"input": "hi", "tools": TOOLS}
    assert (await proxy.ask('{"output":[]}', path="/v1/responses", body=body, mode="log"))[0] == 200
