"""Notices when a program changes the arguments of a call while Veto checks it."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Optional, Protocol

from veto.utils.plain import to_plain

#: How often Veto checks a call whose arguments keep changing before it refuses the call.
MAX_CHECKS = 5


def serialize(arguments: Any) -> Optional[str]:
    """Return the arguments as text to compare later, or None when they can't be written as text."""
    try:
        return json.dumps(to_plain(arguments))
    except Exception:
        return None


def copy_data(value: Any) -> Any:
    """Copy the dicts and lists in a value. Everything else in them stays the same object."""
    if type(value) is dict:
        return {name: copy_data(item) for name, item in value.items()}
    if type(value) is list:
        return [copy_data(item) for item in value]
    return value


class PassedArguments(Protocol):
    """The arguments of a call, as the program passes them."""

    def have_changed(self) -> bool:
        """Say whether the program changed them since they were last read."""

    def read_again(self) -> Any:
        """Return what rules see of them now."""

    def find_problem(self, final: Any) -> Optional[str]:
        """Say why the call can't run after validators made ``final`` of the arguments, or return None."""


class WatchedArguments:
    """Compares what ``read`` returns with what it returned before.

    ``show`` turns that into what rules see. ``find_problem`` gets this and what
    validators made of it.
    """

    def __init__(
        self,
        read: Callable[[], Any],
        show: Callable[[Any], Any] = to_plain,
        find_problem: Callable[[Any, Any], Optional[str]] = lambda shown, final: None,
    ) -> None:
        self._read = read
        self._show = show
        self._find_problem = find_problem
        self.read_again()

    def have_changed(self) -> bool:
        return serialize(self._read()) != self._text

    def read_again(self) -> Any:
        passed = self._read()
        self._text = serialize(passed)
        self.shown = self._show(passed)
        return self.shown

    def find_problem(self, final: Any) -> Optional[str]:
        return self._find_problem(self.shown, final)


def describe_change(tool_name: str) -> str:
    return f"The arguments of {tool_name} changed after Veto checked them, so nothing ran. Make the call again."


def describe_unapproved_change(tool_name: str) -> str:
    return (
        f"The arguments of {tool_name} changed while the call waited for approval, "
        "so nobody approved what would run. Make the call again."
    )


def describe_constant_change(tool_name: str) -> str:
    return (
        f"The arguments of {tool_name} kept changing while Veto checked the call. "
        "Give each call its own arguments, and make it again."
    )
