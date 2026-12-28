from __future__ import annotations

import logging
import re
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from operator import ge, gt, le, lt
from typing import Any, Literal, Optional, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from veto.deterministic.numbers import exceeds_percent_of, is_unreadable_number, read_number
from veto.deterministic.regex_safety import is_safe_pattern
from veto.rules.feed_provider import FeedProvider, is_condition_value_ref, resolve_feed_ref
from veto.rules.nested_text import number_as_text, replace_matches, values_in
from veto.utils.plain import PlainUrl

# One-time log per pattern so a misconfigured rule emits a single
# error line instead of spamming stderr on every evaluation.
_LOGGED_BAD_PATTERNS: set[str] = set()
_BAD_PATTERN_LOGGER = logging.getLogger("veto.rules.condition_evaluator")


def _report_unsafe_pattern(pattern: str) -> None:
    """Surface a rejected `matches` regex once per process.

    The condition itself returns ``False`` to the caller (the safer of the
    two silent options) but a fail-open block rule should not be invisible.
    PR #201 catches most cases via a load-time scan; this catches rules
    that are added or mutated at runtime.
    """
    if pattern in _LOGGED_BAD_PATTERNS:
        return
    _LOGGED_BAD_PATTERNS.add(pattern)
    truncated = pattern if len(pattern) <= 128 else pattern[:128] + "…"
    message = (
        f"[veto] ERROR: rule `matches` regex rejected by safety heuristic — "
        f"the rule will never fire. Pattern: {truncated!r}"
    )
    # Belt and braces: write to stderr (always visible) and to the
    # standard `logging` module (so structured-logging consumers see it).
    print(message, file=sys.stderr)
    _BAD_PATTERN_LOGGER.error(message)

DAY_ORDER: tuple[str, ...] = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
DAY_SET = set(DAY_ORDER)
TIME_24H_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_MISSING = object()
_COMPARISONS: dict[str, Callable[[Any, Any], bool]] = {
    "greater_than": gt,
    "greater_than_or_equal": ge,
    "less_than": lt,
    "less_than_or_equal": le,
}
#: These say what a value isn't, so they have to hold for each way to write it.
_NEGATIVE_OPERATORS = {"not_equals", "not_in", "not_contains"}


def _build_builtin_context(now: Optional[datetime] = None) -> dict[str, Any]:
    current = now or datetime.now()
    day_of_week = DAY_ORDER[(current.weekday() + 1) % len(DAY_ORDER)]
    return {
        "time": current.isoformat(),
        "day_of_week": day_of_week,
    }


def _resolve_dot_path_raw(field: str, context: Mapping[str, Any]) -> Any:
    """Resolve a dot-notation field path from an evaluation context."""
    if not field:
        return context

    current: Any = context
    for segment in field.split("."):
        if current is None:
            return _MISSING
        if not isinstance(current, Mapping):
            return _MISSING
        if segment not in current:
            return _MISSING
        current = current[segment]
    return current


def _resolve_dot_path(field: str, context: Mapping[str, Any]) -> Any:
    value = _resolve_dot_path_raw(field, context)
    return None if value is _MISSING else value


def _resolve_field_path_raw(
    field: str,
    context: Mapping[str, Any],
    built_in_context: Optional[Mapping[str, Any]] = None,
) -> Any:
    active_context = (
        built_in_context if built_in_context is not None else _build_builtin_context()
    )

    if field == "context":
        return active_context

    if field.startswith("context."):
        return _resolve_dot_path_raw(field[len("context.") :], active_context)

    return _resolve_dot_path_raw(field, context)


def resolve_field_path(
    field: str,
    context: Mapping[str, Any],
    built_in_context: Optional[Mapping[str, Any]] = None,
) -> Any:
    value = _resolve_field_path_raw(field, context, built_in_context)
    return None if value is _MISSING else value


def create_safe_regex(pattern: str, flags: int = 0) -> Optional[re.Pattern[str]]:
    """Compile a regex only if it passes safety checks.

    ``is_safe_pattern`` already enforces the length cap; no need to check
    it again here.
    """
    if not is_safe_pattern(pattern):
        return None
    try:
        return re.compile(pattern, flags)
    except re.error:
        return None


def _normalize_day(raw: str) -> Optional[str]:
    day = raw.strip().lower()[:3]
    return day if day in DAY_SET else None


def _parse_clock_to_minutes(raw: str) -> Optional[int]:
    if TIME_24H_PATTERN.fullmatch(raw) is None:
        return None
    hour_raw, minute_raw = raw.split(":")
    return int(hour_raw) * 60 + int(minute_raw)


def _normalize_time_window(
    expected: Any,
) -> Optional[tuple[int, int, str, Optional[set[str]]]]:
    if isinstance(expected, str):
        start, _, end = expected.partition("-")
        expected = {"start": start, "end": end, "timezone": "UTC"}
    if not isinstance(expected, Mapping):
        return None

    start_raw = expected.get("start")
    end_raw = expected.get("end")
    timezone_raw = expected.get("timezone")

    if not isinstance(start_raw, str):
        return None
    if not isinstance(end_raw, str):
        return None
    if not isinstance(timezone_raw, str):
        return None

    start_minutes = _parse_clock_to_minutes(start_raw)
    end_minutes = _parse_clock_to_minutes(end_raw)
    if start_minutes is None or end_minutes is None:
        return None

    days_raw = expected.get("days")
    days: Optional[set[str]] = None
    if days_raw is not None:
        if not isinstance(days_raw, list):
            return None
        days = set()
        for day in days_raw:
            if not isinstance(day, str):
                return None
            normalized_day = _normalize_day(day)
            if normalized_day is None:
                return None
            days.add(normalized_day)

    return start_minutes, end_minutes, timezone_raw, days


def _parse_timestamp(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None

    if isinstance(value, str):
        candidate = value.strip()
        if candidate.endswith("Z"):
            candidate = f"{candidate[:-1]}+00:00"
        try:
            return datetime.fromisoformat(candidate)
        except ValueError:
            return None

    return None


def _get_zoned_day_and_minute(
    timestamp: datetime, timezone_name: str
) -> Optional[tuple[str, int]]:
    try:
        zone = timezone.utc if timezone_name == "UTC" else ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None

    try:
        localized = timestamp.astimezone(zone)
    except ValueError:
        try:
            localized = timestamp.replace(tzinfo=timezone.utc).astimezone(zone)
        except ValueError:
            return None

    day = DAY_ORDER[(localized.weekday() + 1) % len(DAY_ORDER)]
    minute_of_day = localized.hour * 60 + localized.minute
    return day, minute_of_day


def _previous_day(day: str) -> str:
    index = DAY_ORDER.index(day)
    return DAY_ORDER[(index + len(DAY_ORDER) - 1) % len(DAY_ORDER)]


def evaluate_time_window(
    field_value: Any, expected: Any
) -> Optional[tuple[bool, bool]]:
    normalized = _normalize_time_window(expected)
    if normalized is None:
        return None

    start_minutes, end_minutes, timezone_name, days = normalized

    timestamp = _parse_timestamp(field_value)
    if timestamp is None:
        return None

    zoned = _get_zoned_day_and_minute(timestamp, timezone_name)
    if zoned is None:
        return None

    day, minute_of_day = zoned

    relevant_day = (
        _previous_day(day)
        if start_minutes > end_minutes and minute_of_day < end_minutes
        else day
    )

    in_scope = days is None or relevant_day in days
    if not in_scope:
        return False, False

    if start_minutes == end_minutes:
        return True, True

    if start_minutes < end_minutes:
        return True, start_minutes <= minute_of_day < end_minutes

    return True, minute_of_day >= start_minutes or minute_of_day < end_minutes


def _length_comparable_size(value: Any) -> Optional[int]:
    if isinstance(value, (list, tuple, set, frozenset)):
        return len(value)

    if isinstance(value, Mapping):
        return len(value)

    if isinstance(value, str):
        return len([item for item in re.split(r"[;,]", value) if item.strip()])

    return None


def _list_contains(value: list[Any], expected: Any) -> bool:
    if isinstance(expected, str):
        expected_lower = expected.lower()
        return any(
            item.lower() == expected_lower if isinstance(item, str) else item == expected
            for item in value
        )
    return expected in value


def _has_text(value: Any, expected: str) -> bool:
    lower = expected.lower()
    return any(lower in item.lower() for item, _ in values_in(value) if isinstance(item, str))


def _list_spellings(value: Any) -> list[Any]:
    """List a value the ways a rule may write it. Only a URL without a path has two."""
    if isinstance(value, PlainUrl):
        return [str(value), value.with_slash]
    if isinstance(value, list) and any(isinstance(item, PlainUrl) for item in value):
        return [
            [str(item) if isinstance(item, PlainUrl) else item for item in value],
            [item.with_slash if isinstance(item, PlainUrl) else item for item in value],
        ]
    return [value]


def evaluate_legacy_condition(
    field_value: Any,
    operator: str,
    expected: Any,
    unreadable_number_matches: bool = False,
    search_inside: bool = False,
    search_names: bool = False,
) -> bool:
    """Evaluate a single legacy field/operator/value condition.

    ``unreadable_number_matches`` decides whether a limit counts as passed when the
    value to compare isn't a number, such as "12,000". Rules that stop a call set it,
    so that an amount Veto can't read doesn't get through.

    With ``search_inside``, an operator that looks for text also looks inside lists
    and dicts, and ``not_contains`` holds for a missing field. Rules for results set
    it. With ``search_names``, ``matches`` takes every name in there for text. Rules
    that hide text set that.
    """
    results = [
        _compare(spelling, operator, expected, unreadable_number_matches, search_inside, search_names)
        for spelling in _list_spellings(field_value)
    ]
    return all(results) if operator in _NEGATIVE_OPERATORS else any(results)


def _compare(
    field_value: Any,
    operator: str,
    expected: Any,
    unreadable_number_matches: bool,
    search_inside: bool,
    search_names: bool,
) -> bool:
    if operator == "not_exists":
        return field_value is _MISSING
    if field_value is _MISSING:
        return (
            operator == "not_equals"
            or (operator == "not_in" and isinstance(expected, list))
            or (operator == "not_contains" and search_inside and isinstance(expected, str))
        )
    if operator == "equals":
        if isinstance(field_value, str) and isinstance(expected, str):
            return field_value.lower() == expected.lower()
        return bool(field_value == expected)
    if operator == "not_equals":
        if isinstance(field_value, str) and isinstance(expected, str):
            return field_value.lower() != expected.lower()
        return bool(field_value != expected)
    if operator == "contains":
        if isinstance(field_value, str) and isinstance(expected, str):
            return expected.lower() in field_value.lower()
        if isinstance(field_value, list) and _list_contains(field_value, expected):
            return True
        return search_inside and isinstance(expected, str) and _has_text(field_value, expected)
    if operator == "not_contains":
        if isinstance(field_value, str) and isinstance(expected, str):
            return expected.lower() not in field_value.lower()
        if isinstance(field_value, list):
            return not _list_contains(field_value, expected)
        return search_inside and isinstance(expected, str) and not _has_text(field_value, expected)
    if operator == "starts_with":
        return (
            isinstance(field_value, str)
            and isinstance(expected, str)
            and field_value.lower().startswith(expected.lower())
        )
    if operator == "ends_with":
        return (
            isinstance(field_value, str)
            and isinstance(expected, str)
            and field_value.lower().endswith(expected.lower())
        )
    if operator == "matches":
        if search_inside:
            field_value = number_as_text(field_value)
        inside = search_inside and isinstance(field_value, (list, Mapping))
        if not isinstance(expected, str) or not (inside or isinstance(field_value, str)):
            return False
        regex = create_safe_regex(expected, flags=re.IGNORECASE)
        if regex is None:
            # The pattern was rejected by the safety heuristic. Returning
            # ``False`` here means a `block` rule with a broken regex never
            # fires — the silent fail-open class. PR #201's load-time scan
            # catches static rules; this catches rules that are added or
            # mutated at runtime.
            _report_unsafe_pattern(expected)
            return False
        if inside:
            found = values_in(field_value, every_name=search_names)
            return any(replace_matches(item, name, regex, "")[1] > 0 for item, name in found)
        return regex.search(field_value) is not None
    if operator in _COMPARISONS:
        number, limit = read_number(field_value), read_number(expected)
        if limit is None:
            return False
        if number is None:
            return unreadable_number_matches and is_unreadable_number(field_value)
        return _COMPARISONS[operator](number, limit)
    if operator == "length_greater_than":
        size = _length_comparable_size(field_value)
        if size is None:
            return False

        try:
            expected_size = float(expected)
        except (TypeError, ValueError):
            return False

        return float(size) > expected_size
    if operator == "in":
        if not isinstance(expected, list):
            return False
        if isinstance(field_value, str):
            lower = field_value.lower()
            return any(e.lower() == lower if isinstance(e, str) else e == field_value for e in expected)
        return field_value in expected
    if operator == "not_in":
        if not isinstance(expected, list):
            return False
        if isinstance(field_value, str):
            lower = field_value.lower()
            return not any(e.lower() == lower if isinstance(e, str) else e == field_value for e in expected)
        return field_value not in expected
    if operator == "within_hours":
        result = evaluate_time_window(field_value, expected)
        return bool(result and result[0] and result[1])
    if operator == "outside_hours":
        result = evaluate_time_window(field_value, expected)
        return bool(result and result[0] and not result[1])
    return False


def evaluate_condition(
    condition: Mapping[str, Any],
    context: Mapping[str, Any],
    evaluate_expression: Optional[Callable[[str, Mapping[str, Any]], bool]] = None,
    now: Optional[datetime] = None,
    feed_provider: Optional[FeedProvider] = None,
    unreadable_number_matches: bool = False,
    unreadable_feed_matches: bool = True,
    search_inside: bool = False,
    search_names: bool = False,
) -> bool:
    """Evaluate a condition supporting expression-based and legacy forms.

    ``unreadable_feed_matches`` is False for a requirement: a ``fail_closed`` list
    that can't be read must not satisfy it.
    """
    expression = condition.get("expression")
    if isinstance(expression, str):
        if evaluate_expression is None:
            return False
        return evaluate_expression(expression, context)

    field = condition.get("field")
    operator = condition.get("operator")

    if isinstance(field, str) and isinstance(operator, str):
        built_in_context = _build_builtin_context(now)
        field_value = _resolve_field_path_raw(field, context, built_in_context)
        expected = condition.get("value")
        if is_condition_value_ref(expected):
            outcome = resolve_feed_ref(
                cast(dict[str, Any], expected),
                feed_provider,
                now.timestamp() * 1000 if now is not None else None,
            )
            if "fallback" in outcome:
                return unreadable_feed_matches and outcome["fallback"] == "fail_closed"
            expected = outcome["resolved"]

        if operator == "percent_of":
            reference = condition.get("reference")
            if not isinstance(reference, str):
                return False
            return exceeds_percent_of(
                None if field_value is _MISSING else field_value,
                expected,
                resolve_field_path(reference, context, built_in_context),
                unreadable_number_matches,
            )

        return bool(
            evaluate_legacy_condition(
                field_value, operator, expected, unreadable_number_matches, search_inside, search_names
            )
        )

    return False


def evaluate_condition_collections(
    conditions: Optional[list[Mapping[str, Any]]],
    condition_groups: Optional[list[list[Mapping[str, Any]]]],
    context: Mapping[str, Any],
    evaluate_expression: Optional[Callable[[str, Mapping[str, Any]], bool]] = None,
    now: Optional[datetime] = None,
    feed_provider: Optional[FeedProvider] = None,
    unreadable_number_matches: bool = False,
    unreadable_feed_matches: bool = True,
) -> bool:
    """
    Evaluate a rule-like condition collection.

    - conditions: AND semantics
    - condition_groups: OR semantics, each group is AND
    """
    evaluation_time = now or datetime.now()

    if conditions:
        return all(
            evaluate_condition(
                condition=condition,
                context=context,
                evaluate_expression=evaluate_expression,
                now=evaluation_time,
                feed_provider=feed_provider,
                unreadable_number_matches=unreadable_number_matches,
                unreadable_feed_matches=unreadable_feed_matches,
            )
            for condition in conditions
        )

    if condition_groups:
        return any(
            all(
                evaluate_condition(
                    condition=condition,
                    context=context,
                    evaluate_expression=evaluate_expression,
                    now=evaluation_time,
                    feed_provider=feed_provider,
                    unreadable_number_matches=unreadable_number_matches,
                    unreadable_feed_matches=unreadable_feed_matches,
                )
                for condition in group
            )
            for group in condition_groups
        )

    return True


def _normalize_agent_ids(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [value for value in raw if isinstance(value, str)]


def evaluate_agent_scope(agents: Any, agent_id: Optional[str]) -> bool:
    """Evaluate a rule ``agents`` scope against an agent identifier."""
    if agents is None:
        return True

    if isinstance(agents, list):
        allowed_agents = _normalize_agent_ids(agents)
        return agent_id is not None and agent_id in allowed_agents

    if isinstance(agents, Mapping):
        excluded_agents = _normalize_agent_ids(agents.get("not"))
        return agent_id is None or agent_id not in excluded_agents

    return True


def rule_applies_to_agent(rule: Mapping[str, Any], agent_id: Optional[str]) -> bool:
    """Return True when a rule applies to the provided agent ID."""
    return evaluate_agent_scope(rule.get("agents"), agent_id)


def _get_history_field(entry: Any, key: str) -> Any:
    if isinstance(entry, Mapping):
        return entry.get(key)
    return getattr(entry, key, None)


def _get_history_decision(entry: Any) -> Optional[str]:
    validation_result = _get_history_field(entry, "validation_result")
    if isinstance(validation_result, Mapping):
        decision = validation_result.get("decision")
        return decision if isinstance(decision, str) else None
    decision = getattr(validation_result, "decision", None)
    return decision if isinstance(decision, str) else None


def _coerce_timestamp(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _build_history_context(entry: Any) -> Mapping[str, Any]:
    raw_args = _get_history_field(entry, "arguments")
    args = raw_args if isinstance(raw_args, Mapping) else {}

    tool_name = _get_history_field(entry, "tool_name")
    if not isinstance(tool_name, str):
        tool_name = ""

    decision = _get_history_decision(entry)
    timestamp = _coerce_timestamp(_get_history_field(entry, "timestamp"))

    context: dict[str, Any] = dict(args)
    context["tool_name"] = tool_name
    context["arguments"] = dict(args)
    context["decision"] = decision
    context["timestamp"] = timestamp.isoformat() if timestamp else None
    return context


SequenceKind = Literal["blocked_by", "requires"]


def get_sequence_constraints(rule: Mapping[str, Any], kind: SequenceKind) -> list[Mapping[str, Any]]:
    constraints = rule.get(kind)
    return (
        [item for item in constraints if isinstance(item, Mapping)]
        if isinstance(constraints, list)
        else []
    )


def _is_within(within: Any, timestamp: datetime, now: datetime) -> bool:
    if not isinstance(within, (int, float)):
        return True
    # In UTC, because local times repeat when the clocks go back.
    age = now.astimezone(timezone.utc) - timestamp.astimezone(timezone.utc)
    return 0 <= age.total_seconds() <= max(0.0, float(within))


def has_matching_history_entry(
    constraint: Mapping[str, Any],
    call_history: list[Any],
    now: datetime,
    evaluate_expression: Optional[Callable[[str, Mapping[str, Any]], bool]] = None,
    unreadable_number_matches: bool = False,
    feed_provider: Optional[FeedProvider] = None,
    unreadable_feed_matches: bool = True,
    waiting_counts: bool = True,
) -> bool:
    """Whether an earlier call meets a constraint.

    ``waiting_counts`` decides about calls that still wait for an approval.
    """
    required_tool = constraint.get("tool")
    if not isinstance(required_tool, str) or not required_tool:
        return False

    for entry in call_history:
        tool_name = _get_history_field(entry, "tool_name")
        if tool_name != required_tool:
            continue

        decision = _get_history_decision(entry)
        if decision == "deny" or (decision == "require_approval" and not waiting_counts):
            continue

        timestamp = _coerce_timestamp(_get_history_field(entry, "timestamp"))
        if timestamp is None or not _is_within(constraint.get("within"), timestamp, now):
            continue

        if not evaluate_condition_collections(
            conditions=constraint.get("conditions")
            if isinstance(constraint.get("conditions"), list)
            else None,
            condition_groups=constraint.get("condition_groups")
            if isinstance(constraint.get("condition_groups"), list)
            else None,
            context=_build_history_context(entry),
            evaluate_expression=evaluate_expression,
            now=timestamp,
            feed_provider=feed_provider,
            unreadable_number_matches=unreadable_number_matches,
            unreadable_feed_matches=unreadable_feed_matches,
        ):
            continue

        return True

    return False


def _get_last_checks(call_history: list[Any]) -> list[Any]:
    """Return what each call was checked with last, when Veto checked it more than once."""
    last = {
        _get_history_field(entry, "wrapped_call_id"): _get_history_field(entry, "arguments") for entry in call_history
    }
    # One check can be in here under several names of the tool. Those entries share their arguments.
    return [
        entry
        for entry in call_history
        if (call_id := _get_history_field(entry, "wrapped_call_id")) is None
        or last[call_id] is _get_history_field(entry, "arguments")
    ]


def meets_sequence_constraint(
    kind: SequenceKind,
    constraint: Mapping[str, Any],
    call_history: list[Any],
    now: datetime,
    evaluate_expression: Optional[Callable[[str, Mapping[str, Any]], bool]] = None,
    feed_provider: Optional[FeedProvider] = None,
) -> bool:
    """Whether an earlier call meets a ``blocked_by`` or ``requires`` constraint.

    A call that still waits for an approval may have run. That's enough to block
    a later call, but not to satisfy a requirement. The same goes for a call whose
    arguments can't be compared, and for the first check of a call that was then
    checked again with other arguments.
    """
    return has_matching_history_entry(
        constraint=constraint,
        call_history=call_history if kind == "blocked_by" else _get_last_checks(call_history),
        now=now,
        evaluate_expression=evaluate_expression,
        unreadable_number_matches=kind == "blocked_by",
        feed_provider=feed_provider,
        unreadable_feed_matches=kind == "blocked_by",
        waiting_counts=kind == "blocked_by",
    )


def evaluate_sequence_constraints(
    rule: Mapping[str, Any],
    call_history: list[Any],
    now: Optional[datetime] = None,
    evaluate_expression: Optional[Callable[[str, Mapping[str, Any]], bool]] = None,
    feed_provider: Optional[FeedProvider] = None,
    last_met: Optional[Callable[[Mapping[str, Any]], Optional[datetime]]] = None,
) -> bool:
    """Whether the earlier calls let a rule apply.

    ``last_met`` says when a call last met a ``blocked_by`` constraint, also for calls
    that ``call_history`` no longer has. ``requires`` looks only at ``call_history``.
    """
    blocked_by = get_sequence_constraints(rule, "blocked_by")
    requires = get_sequence_constraints(rule, "requires")

    if not blocked_by and not requires:
        return True

    evaluation_time = now or datetime.now()

    def is_met(kind: SequenceKind, constraint: Mapping[str, Any]) -> bool:
        return meets_sequence_constraint(
            kind, constraint, call_history, evaluation_time, evaluate_expression, feed_provider
        )

    def is_remembered(constraint: Mapping[str, Any]) -> bool:
        remembered = last_met(constraint) if last_met is not None else None
        return remembered is not None and _is_within(constraint.get("within"), remembered, evaluation_time)

    blocked_by_matched = any(is_remembered(item) or is_met("blocked_by", item) for item in blocked_by)
    missing_requirement = any(not is_met("requires", item) for item in requires)

    return blocked_by_matched or missing_requirement
