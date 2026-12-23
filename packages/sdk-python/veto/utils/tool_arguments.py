"""Reads the arguments of a tool call."""

from __future__ import annotations

import json
from typing import Any


def read_tool_arguments(value: Any) -> Any:
    """Return a call's arguments, which model providers send as JSON text.

    What isn't a dict comes back as it is, and ``veto.guard()`` refuses it.
    Checking an empty dict instead would let the call through, and the tool may
    still find its arguments in text that this parser can't read.
    """
    arguments = value
    if isinstance(value, str):
        try:
            arguments = json.loads(value) if value.strip() else {}
        except ValueError:
            arguments = value
    return {} if arguments is None else arguments
