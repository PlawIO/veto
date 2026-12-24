"""
OpenAI SSE interception helpers.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
from typing import Any, TypeVar

from veto.proxy.anthropic_interceptor import AnthropicPendingToolUse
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
    #: The answer this call belongs to, when a request asked for several.
    choice: int = 0


PendingT = TypeVar("PendingT", PendingToolCall, AnthropicPendingToolUse)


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
    #: The choices whose tool calls are complete with this line.
    finished_choices: list[int] = field(default_factory=list)


def _read_index(item: dict[str, Any]) -> int:
    index = item.get("index")
    return index if isinstance(index, int) else 0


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
        calls.append(
            OpenAIToolCall(
                index=_read_index(call),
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
    finished_choices: list[int] = []

    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason") == "tool_calls":
                finished_choices.append(_read_index(choice))
            if list_tool_calls(choice.get("delta")):
                has_tool_calls = True

    return SSELineResult(
        line=line,
        data=data,
        has_tool_calls=has_tool_calls,
        finish_reason_tool_calls=bool(finished_choices),
        finished_choices=finished_choices,
    )


def _is_complete(arguments_raw: str) -> bool:
    """Say whether nothing more has to come for these arguments, as for a call without any."""
    return isinstance(read_tool_arguments(arguments_raw), dict)


def _starts_next_call(call: PendingToolCall, piece: OpenAIToolCall) -> bool:
    """Some providers give every call index 0, so a name can also mean that the next call starts."""
    if not isinstance(piece.name, str) or not piece.name or not call.name:
        return False
    is_other = isinstance(piece.id, str) and bool(piece.id) and bool(call.id) and piece.id != call.id
    return piece.name != call.name or (is_other and _is_complete(call.arguments_raw))


def merge_tool_call_deltas(
    pending: dict[int, PendingToolCall],
    data: dict[str, Any],
) -> None:
    """Add the pieces in one chunk to the pending calls, in the order the calls came."""
    choices = data.get("choices")
    if not isinstance(choices, list):
        return

    for choice in choices:
        if not isinstance(choice, dict):
            continue

        choice_index = _read_index(choice)
        for piece in list_tool_calls(choice.get("delta")):
            earlier = [
                call for call in pending.values() if (call.choice, call.index) == (choice_index, piece.index)
            ]
            if earlier and not _starts_next_call(earlier[-1], piece):
                call = earlier[-1]
            else:
                call = PendingToolCall(piece.index, "", "", "", piece.is_custom, choice_index)
                pending[len(pending)] = call
            if isinstance(piece.id, str) and not call.id:
                call.id = piece.id
            if isinstance(piece.name, str) and not call.name:
                call.name = piece.name
            if isinstance(piece.input, str):
                call.arguments_raw += piece.input
            elif piece.input:
                call.arguments_raw += json.dumps(piece.input)


def list_pending_calls(pending: dict[int, PendingT], arguments_in: str) -> list[PendingT]:
    """List the calls a client can read from the stream.

    Many clients put everything with the same index into one call, so when calls share one,
    each name is also listed with the arguments of all of them. A name without an id of its
    own can be the rest of the name before it.
    """
    calls: list[PendingT] = []
    for call in pending.values():
        calls.append(call)
        place = (getattr(call, "choice", 0), call.index)
        together = [
            other for other in pending.values() if (getattr(other, "choice", 0), other.index) == place
        ]
        arguments = "".join(getattr(other, arguments_in) for other in together)
        if len(together) == 1 or not _is_complete(arguments):
            continue
        whole_name = "".join(other.name for other in together if other.id in ("", call.id))
        for name in (call.name, whole_name):
            joined = replace(call, name=name)
            setattr(joined, arguments_in, arguments)
            calls.append(joined)
    return calls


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
