"""
Anthropic SSE interception helpers.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from veto.proxy.sse import encode_json_sse_event, read_event_data
from veto.utils.tool_arguments import read_tool_arguments


@dataclass(slots=True)
class AnthropicPendingToolUse:
    index: int
    id: str
    name: str
    input_raw: str
    #: Some providers send the whole input at the start instead of in pieces.
    start_input: Any = None


@dataclass(slots=True)
class AnthropicSSEBlockResult:
    line: str
    event_type: str | None = None
    data: dict[str, Any] | None = None
    has_tool_use: bool = False
    tool_use_stop: bool = False
    message_stop: bool = False


def parse_anthropic_sse_lines(lines: list[str]) -> AnthropicSSEBlockResult:
    event_type: str | None = None
    raw = "\n".join(lines)

    for line in lines:
        if line.startswith("event:"):
            event_type = line[6:].strip()

    try:
        data = json.loads(read_event_data(lines))
    except json.JSONDecodeError:
        return AnthropicSSEBlockResult(line=raw, event_type=event_type)

    if not isinstance(data, dict):
        return AnthropicSSEBlockResult(line=raw, event_type=event_type)

    # Clients go by the type in the data, and not every provider sends the event: line.
    if isinstance(data.get("type"), str):
        event_type = data["type"]

    has_tool_use = False
    tool_use_stop = False
    message_stop = event_type == "message_stop"

    if event_type == "content_block_start":
        block = data.get("content_block")
        if isinstance(block, dict) and block.get("type") == "tool_use":
            has_tool_use = True
    elif event_type == "content_block_delta":
        delta = data.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "input_json_delta":
            has_tool_use = True
    elif event_type == "content_block_stop":
        tool_use_stop = True

    return AnthropicSSEBlockResult(
        line=raw,
        event_type=event_type,
        data=data,
        has_tool_use=has_tool_use,
        tool_use_stop=tool_use_stop,
        message_stop=message_stop,
    )


def merge_anthropic_tool_use_delta(
    pending: dict[int, AnthropicPendingToolUse],
    data: dict[str, Any],
    event_type: str,
) -> None:
    index = data.get("index")
    idx = index if isinstance(index, int) else 0

    if event_type == "content_block_start":
        block = data.get("content_block")
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            return
        block_id = block.get("id")
        block_name = block.get("name")
        resolved_id = block_id if isinstance(block_id, str) else ""
        resolved_name = block_name if isinstance(block_name, str) else ""
        # Not every provider numbers its blocks, so a call must not replace an earlier one.
        pending[max(pending) + 1 if idx in pending else idx] = AnthropicPendingToolUse(
            index=idx,
            id=resolved_id,
            name=resolved_name,
            input_raw="",
            start_input=block.get("input"),
        )
    elif event_type == "content_block_delta":
        delta = data.get("delta")
        if not isinstance(delta, dict) or delta.get("type") != "input_json_delta":
            return
        existing = [call for call in pending.values() if call.index == idx]
        if existing and isinstance(delta.get("partial_json"), str):
            existing[-1].input_raw += delta["partial_json"]


def finalize_anthropic_tool_use(tool_use: AnthropicPendingToolUse) -> dict[str, Any]:
    """Parse the assembled input. Text that can't be read stays text, and ``veto.guard()`` refuses it."""
    return {
        "name": tool_use.name,
        "id": tool_use.id,
        "arguments": read_tool_arguments(tool_use.input_raw or tool_use.start_input),
    }


def synth_anthropic_blocked_event(reason: str, index: int = 0) -> str:
    """Replace a tool call with text. ``index`` puts it after the blocks the client already has."""
    return "".join(
        [
            encode_json_sse_event(
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {"type": "text", "text": ""},
                },
                event="content_block_start",
            ),
            encode_json_sse_event(
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "text_delta", "text": f"[BLOCKED by veto] {reason}"},
                },
                event="content_block_delta",
            ),
            encode_json_sse_event(
                {"type": "content_block_stop", "index": index},
                event="content_block_stop",
            ),
            encode_json_sse_event(
                {
                    "type": "message_delta",
                    "delta": {
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                    },
                    "usage": {"output_tokens": 0},
                },
                event="message_delta",
            ),
            encode_json_sse_event({"type": "message_stop"}, event="message_stop"),
        ]
    )
