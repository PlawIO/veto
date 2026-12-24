"""Remembers which ``blocked_by`` constraints earlier calls met.

The call history keeps the last 100 calls, and a rule such as "no email after
reading secrets" has to hold for longer than that. Only the time of the latest
matching call is kept for each constraint, so this stays small in a process that
runs for weeks.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Optional

from veto.rules.condition_evaluator import get_sequence_constraints, meets_sequence_constraint
from veto.rules.feed_provider import FeedProvider
from veto.types.config import ToolCallHistoryEntry


def _get_key(constraint: Mapping[str, Any]) -> str:
    """Constraints with the same content share what was remembered, also after the rules were read again."""
    content = {name: value for name, value in constraint.items() if name != "within"}
    return json.dumps(content, sort_keys=True, default=str)


class SequenceMemory:
    def __init__(self) -> None:
        self._latest: dict[str, datetime] = {}

    def record(
        self,
        entry: ToolCallHistoryEntry,
        rules: Iterable[Mapping[str, Any]],
        feed_provider: Optional[FeedProvider] = None,
    ) -> None:
        for rule in rules:
            for constraint in get_sequence_constraints(rule, "blocked_by"):
                if constraint.get("tool") == entry.tool_name and self._is_met(constraint, entry, feed_provider):
                    self._latest[_get_key(constraint)] = entry.timestamp

    def last_met(self, constraint: Mapping[str, Any]) -> Optional[datetime]:
        """When a call last met this constraint."""
        return self._latest.get(_get_key(constraint))

    def clear(self) -> None:
        self._latest.clear()

    @staticmethod
    def _is_met(
        constraint: Mapping[str, Any],
        entry: ToolCallHistoryEntry,
        feed_provider: Optional[FeedProvider],
    ) -> bool:
        whenever = {**constraint, "within": None}
        try:
            return meets_sequence_constraint(
                "blocked_by", whenever, [entry], entry.timestamp, feed_provider=feed_provider
            )
        except Exception:
            return True
