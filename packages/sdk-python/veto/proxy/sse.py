"""
SSE framing helpers for the Veto proxy server.
"""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import AsyncIterator
from typing import Any

from aiohttp import StreamReader
from sse_starlette import ServerSentEvent

#: A \r at the end can be the first half of \r\n, so it waits for what comes next.
_LINE_END = re.compile(r"\r\n|\n|\r(?!\Z)")


async def read_lines(start: bytes, rest: StreamReader) -> AsyncIterator[str]:
    """Yield the lines of an answer whose first bytes were already read."""
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    *lines, partial = _LINE_END.split(decoder.decode(start))
    for line in lines:
        yield line
    async for chunk in rest.iter_chunked(65536):
        *lines, partial = _LINE_END.split(partial + decoder.decode(chunk))
        for line in lines:
            yield line
    partial += decoder.decode(b"", final=True)
    if partial:
        yield partial.removesuffix("\r")


def read_event_data(lines: list[str]) -> str:
    """Return the data of an event, which can take several lines."""
    return "\n".join(line[5:].strip() for line in lines if line.startswith("data:"))


def _is_whole(data: str) -> bool:
    if data == "[DONE]":
        return True
    try:
        json.loads(data)
    except json.JSONDecodeError:
        return False
    return True


async def read_events(start: bytes, rest: StreamReader) -> AsyncIterator[tuple[list[str], str]]:
    """Yield the lines of each event, and its text as the client gets it.

    An empty line ends an event. So does the next data once the data so far is complete,
    because some providers leave out the empty line.
    """
    event: list[str] = []
    async for line in read_lines(start, rest):
        if line == "":
            yield event, "".join(f"{part}\n" for part in event) + "\n"
            event = []
            continue
        if line.startswith("data:") and _is_whole(read_event_data(event)):
            yield event, "".join(f"{part}\n" for part in event)
            event = []
        event.append(line)
    if event:
        yield event, "".join(f"{part}\n" for part in event)


def encode_sse_event(
    data: str,
    *,
    event: str | None = None,
    event_id: str | None = None,
    retry: int | None = None,
    comment: str | None = None,
) -> str:
    return ServerSentEvent(
        data=data,
        event=event,
        id=event_id,
        retry=retry,
        comment=comment,
    ).encode().decode("utf-8")


def encode_json_sse_event(
    data: dict[str, Any],
    *,
    event: str | None = None,
    event_id: str | None = None,
) -> str:
    return encode_sse_event(
        json.dumps(data, separators=(",", ":")),
        event=event,
        event_id=event_id,
    )


def encode_sse_done() -> str:
    return encode_sse_event("[DONE]")
