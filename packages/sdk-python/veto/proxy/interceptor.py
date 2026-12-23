"""
OpenAI SSE interception helpers.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from veto.proxy.sse import encode_json_sse_event, encode_sse_done
from veto.utils.tool_arguments import read_tool_arguments


@dataclass(slots=True)
class PendingToolCall:
    index: int
    id: str
    name: str
    arguments_raw: str
    #: Custom tools take plain text instead of JSON.
    is_custom: bool = False


@dataclass(slots=True)
class OpenAIToolCall:
    """A tool call in a message, or the piece of one in a streamed delta."""

    index: int
    id: Any
    name: Any
    input: Any
    is_custom: bool


@dataclass(slots=True)
class SSELineResult:
    line: str
    data: dict[str, Any] | None = None
    done: bool = False
    has_tool_calls: bool = False
    finish_reason_tool_calls: bool = False


def list_tool_calls(message: Any) -> list[OpenAIToolCall]:
    """List a message's tool calls, including custom tools and the older ``function_call`` format."""
    if not isinstance(message, dict):
        return []

    tool_calls = message.get("tool_calls")
    raw_calls = list(tool_calls) if isinstance(tool_calls, list) else []
    if message.get("function_call"):
        raw_calls.append({"index": -1, "function": message["function_call"]})

    calls: list[OpenAIToolCall] = []
    for raw_call in raw_calls:
        call = raw_call if isinstance(raw_call, dict) else {}
        is_custom = isinstance(call.get("custom"), dict)
        details = call["custom"] if is_custom else call.get("function")
        details = details if isinstance(details, dict) else {}
        index = call.get("index")
        calls.append(
            OpenAIToolCall(
                index=index if isinstance(index, int) else 0,
                id=call.get("id"),
                name=details.get("name"),
                input=details.get("input" if is_custom else "arguments"),
                is_custom=is_custom,
            )
        )
    return calls


def parse_sse_line(line: str) -> SSELineResult:
    if not line.startswith("data:"):
        return SSELineResult(line=line)

    json_str = line[5:].strip()
    if json_str == "[DONE]":
        return SSELineResult(line=line, done=True)

    try:
        data = json.loads(json_str)
    except json.JSONDecodeError:
        return SSELineResult(line=line)

    if not isinstance(data, dict):
        return SSELineResult(line=line)

    choices = data.get("choices")
    has_tool_calls = False
    finish_reason_tool_calls = False

    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason") == "tool_calls":
                finish_reason_tool_calls = True
            if list_tool_calls(choice.get("delta")):
                has_tool_calls = True

    return SSELineResult(
        line=line,
        data=data,
        has_tool_calls=has_tool_calls,
        finish_reason_tool_calls=finish_reason_tool_calls,
    )


def merge_tool_call_deltas(
    pending: dict[int, PendingToolCall],
    data: dict[str, Any],
) -> None:
    choices = data.get("choices")
    if not isinstance(choices, list):
        return

    for choice in choices:
        if not isinstance(choice, dict):
            continue

        for piece in list_tool_calls(choice.get("delta")):
            call = pending.setdefault(
                piece.index,
                PendingToolCall(
                    index=piece.index, id="", name="", arguments_raw="", is_custom=piece.is_custom
                ),
            )
            if isinstance(piece.id, str) and not call.id:
                call.id = piece.id
            if isinstance(piece.name, str) and not call.name:
                call.name = piece.name
            if isinstance(piece.input, str):
                call.arguments_raw += piece.input
            elif piece.input:
                call.arguments_raw += json.dumps(piece.input)


def finalize_tool_call(tool_call: PendingToolCall) -> dict[str, Any]:
    """Parse the assembled arguments. Text that can't be read stays text, and ``veto.guard()`` refuses it."""
    raw = tool_call.arguments_raw
    return {
        "name": tool_call.name,
        "id": tool_call.id,
        "arguments": {"input": raw} if tool_call.is_custom else read_tool_arguments(raw),
    }


def synth_blocked_event(reason: str, request_id: str | None = None) -> str:
    chunk = {
        "id": request_id or "veto-blocked",
        "object": "chat.completion.chunk",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": f"[BLOCKED by veto] {reason}"},
                "finish_reason": "stop",
            }
        ],
    }
    return encode_json_sse_event(chunk) + encode_sse_done()
