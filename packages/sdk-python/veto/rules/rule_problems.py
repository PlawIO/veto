"""Finds what stops a rule from being enforced as written.

Every rule passes through here before an engine uses it, whether it comes from a
file or from code. Rule files are checked against the policy schema. Rules from
code may carry fields of their own, so only the fields that decide whether a rule
applies are checked. Both then get the checks a schema can't express, such as a
pattern that doesn't compile: without them the condition never matches and the
rule is off without anyone noticing.

The schema is walked here instead of with ``jsonschema``, so the messages match
the TypeScript SDK's and ``Veto.local()`` works without any dependency.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Union
from zoneinfo import available_timezones

from veto.deterministic.numbers import is_unreadable_number, read_number
from veto.deterministic.regex_safety import is_safe_pattern
from veto.rules.condition_evaluator import (
    create_safe_regex,
    evaluate_time_window,
    resolve_field_path,
)
from veto.rules.feed_provider import is_condition_value_ref
from veto.rules.policy_ir_schema import POLICY_IR_V1_SCHEMA
from veto.utils.logger import Logger

FieldPath = tuple[Union[str, int], ...]
Schema = Mapping[str, Any]


@dataclass
class RuleProblems:
    """What stops rules from being enforced, with one sentence for each problem."""

    #: What makes rules unusable wherever they are checked.
    problems: list[str] = field(default_factory=list)
    #: What Veto's own engine can't apply. A server or a model that gets the
    #: rules may still understand them.
    local_problems: list[str] = field(default_factory=list)
    #: True when something isn't written the way the schema says.
    is_malformed: bool = False


@dataclass
class _Problem:
    path: FieldPath
    text: str


_DEFINITIONS: Mapping[str, Any] = POLICY_IR_V1_SCHEMA["$defs"]

_TYPE_NAMES = {
    "array": "a list",
    "boolean": "true or false",
    "integer": "a whole number",
    "number": "a number",
    "object": "a group of settings",
    "string": "text",
}

#: The fields that decide whether a rule applies and what it does.
_DECIDING_FIELDS = (
    "action",
    "tools",
    "agents",
    "conditions",
    "condition_groups",
    "blocked_by",
    "requires",
    "rate_limits",
    "payment",
    "output_conditions",
    "output_condition_groups",
)

_NUMBER_OPERATORS = (
    "greater_than",
    "greater_than_or_equal",
    "less_than",
    "less_than_or_equal",
    "percent_of",
)
_LIST_OPERATORS = ("in", "not_in")
_FEED_OPERATORS = ("in", "not_in", "contains", "not_contains")
_STOPPING_ACTIONS = ("block", "require_approval", "require_payment")

#: Output detectors that only the TypeScript SDK can run.
_TYPESCRIPT_DETECTORS = ("nvidia-gliner-pii", "nvidia/gliner-pii")


def _has_expression(condition: Any) -> bool:
    return isinstance(condition, Mapping) and bool(condition.get("expression"))


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _has_type(type_name: str, value: Any) -> bool:
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "object":
        return isinstance(value, Mapping)
    if type_name == "number":
        return _is_number(value)
    if type_name == "integer":
        return _is_number(value) and float(value).is_integer()
    if type_name == "boolean":
        return isinstance(value, bool)
    return isinstance(value, str)


def _show(value: Any) -> str:
    text = (
        f'"{value}"'
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, default=str)
    )
    return f"{text[:79]}…" if len(text) > 80 else text


def _one_of(values: Sequence[Any]) -> str:
    words = [str(value) for value in values]
    return " or ".join(filter(None, [", ".join(words[:-1]), words[-1]]))


def _describe_version(value: Any) -> str:
    if value is None:
        return 'is missing. Add version: "1.0" at the top of the file.'
    if _is_number(value) and value == 1:
        return 'needs quotes. Write version: "1.0".'
    return f'is {_show(value)}. This version of Veto reads version: "1.0".'


def _describe_wrong_type(type_name: str, value: Any, path: FieldPath) -> str:
    if path in (("rules",), ("output_rules",)):
        if value is None:
            return "has nothing under it. Add a rule, or write rules: [] if you want none."
        return "must be a list. Start each rule with a dash."
    return f"must be {_TYPE_NAMES.get(type_name, type_name)}. It's {_show(value)}."


def _describe_unknown_field(key: str, known: Sequence[str]) -> str:
    meant = next(
        (name for name in known if name.startswith(key) or key.startswith(name)),
        None,
    ) if len(key) > 2 else None
    return "isn't a field Veto knows." + (f' Did you mean "{meant}"?' if meant else "")


def _check(schema: Schema, value: Any, path: FieldPath, from_code: bool) -> list[_Problem]:
    ref = schema.get("$ref")
    if ref is not None:
        name = str(ref)[len("#/$defs/") :]
        if name == "Condition" and _has_expression(value):
            text = "doesn't work in a rule file. Use field, operator and value instead."
            return [] if from_code else [_Problem((*path, "expression"), text)]
        return _check(_DEFINITIONS[name], value, path, from_code)

    if "const" in schema and value != schema["const"]:
        text = (
            _describe_version(value)
            if path[:1] == ("version",)
            else f"must be {_show(schema['const'])}."
        )
        return [_Problem(path, text)]
    if "enum" in schema and value not in schema["enum"]:
        return [_Problem(path, f"is {_show(value)}. Use {_one_of(schema['enum'])}.")]
    if "type" in schema and not _has_type(schema["type"], value):
        return [_Problem(path, _describe_wrong_type(schema["type"], value, path))]

    problems: list[_Problem] = []

    if _is_number(value):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(_Problem(path, f"must be {schema['minimum']} or more. It's {value}."))
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            problems.append(
                _Problem(path, f"must be more than {schema['exclusiveMinimum']}. It's {value}.")
            )

    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            problems.append(_Problem(path, "is empty."))
        if "pattern" in schema and not re.search(schema["pattern"], value):
            problems.append(
                _Problem(path, f"isn't written the way Veto reads it. It's {_show(value)}.")
            )

    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            problems.extend(_check(schema["items"], item, (*path, index), from_code))

    if isinstance(value, Mapping):
        problems.extend(_check_fields(schema, value, path, from_code))

    def fits(option: Schema) -> bool:
        return not _check(option, value, path, from_code)

    for part in schema.get("allOf", ()):
        problems.extend(_check(part, value, path, from_code))
    if "if" in schema:
        following = schema.get("then" if fits(schema["if"]) else "else")
        if following is not None:
            problems.extend(_check(following, value, path, from_code))
    if "anyOf" in schema and not any(fits(option) for option in schema["anyOf"]):
        problems.append(
            _Problem(
                path,
                _describe_time_window(value)
                if path
                else "There are no rules in this file. Put them under rules:, "
                "or write rules: [] if you want none.",
            )
        )
    if "oneOf" in schema and sum(fits(option) for option in schema["oneOf"]) != 1:
        problems.append(
            _Problem(path, "must be a list of agent names, or not: with a list of them.")
        )

    return problems


def _check_fields(
    schema: Schema, value: Mapping[Any, Any], path: FieldPath, from_code: bool
) -> list[_Problem]:
    properties: Mapping[str, Any] = schema.get("properties", {})
    others = schema.get("additionalProperties")
    problems = [
        _Problem(
            (*path, key),
            _describe_version(None) if (*path, key) == ("version",) else "is missing.",
        )
        for key in schema.get("required", ())
        if key not in value
    ]

    for key, item in value.items():
        at = (*path, str(key))
        if key in properties:
            problems.extend(_check(properties[key], item, at, from_code))
        elif others is False and not from_code:
            problems.append(_Problem(at, _describe_unknown_field(str(key), list(properties))))
        elif isinstance(others, Mapping):
            problems.extend(_check(others, item, at, from_code))

    return problems


def _describe_time_window(value: Any) -> str:
    in_utc = {**value, "timezone": "UTC"} if isinstance(value, Mapping) else None
    if evaluate_time_window(datetime.now(timezone.utc), in_utc) is not None:
        why = (
            "which Veto doesn't know."
            if available_timezones()
            else "and this machine has no list of time zones. Run pip install tzdata."
        )
        return f"has the time zone {_show(value.get('timezone'))}, {why}"
    return (
        'must be a time window such as { start: "09:00", end: "17:00", timezone: "Europe/Istanbul" }.'
        f" It's {_show(value)}."
    )


def _is_convertible_to_number(value: Any) -> bool:
    try:
        return not math.isnan(float(value))
    except (TypeError, ValueError):
        return False


def _check_condition_value(operator: Any, value: Any) -> Optional[str]:
    for_operator = f'when the operator is "{operator}". It\'s {_show(value)}.'

    if is_condition_value_ref(value):
        return (
            None
            if operator in _FEED_OPERATORS
            else f"can only be a feed when the operator is {_one_of(_FEED_OPERATORS)}."
        )
    if operator in _NUMBER_OPERATORS:
        return None if read_number(value) is not None else f"must be a number {for_operator}"
    if operator in _LIST_OPERATORS:
        return None if isinstance(value, list) else f"must be a list {for_operator}"
    if operator in ("starts_with", "ends_with"):
        return None if isinstance(value, str) else f"must be text {for_operator}"
    if operator == "length_greater_than":
        return None if _is_convertible_to_number(value) else f"must be a number {for_operator}"
    if operator in ("within_hours", "outside_hours"):
        window = evaluate_time_window(datetime.now(timezone.utc), value)
        return None if window is not None else _describe_time_window(value)
    if operator == "matches":
        if not isinstance(value, str):
            return f"must be text {for_operator}"
        if create_safe_regex(value) is not None:
            return None
        if is_safe_pattern(value):
            return f"isn't a valid pattern: {_show(value)}."
        return f"is a pattern that could take too long to check, so Veto won't run it: {_show(value)}."
    return None


def _check_condition(condition: Mapping[str, Any], path: FieldPath) -> list[_Problem]:
    if _has_expression(condition):
        return [
            _Problem(
                (*path, "expression"),
                "only works in the TypeScript SDK. In Python, use field, operator and value.",
            )
        ]

    value = condition.get("value")
    if isinstance(value, Mapping) and is_condition_value_ref(value):
        definition = "FeedRef" if value["kind"] == "feed" else "PipelineRef"
        shape = _check(_DEFINITIONS[definition], value, (*path, "value"), True)
        if shape:
            return shape
    text = _check_condition_value(condition.get("operator"), value)
    return [_Problem((*path, "value"), text)] if text else []


def _check_conditions(owner: Mapping[str, Any], path: FieldPath) -> list[_Problem]:
    problems: list[_Problem] = []

    def in_list(conditions: Any, at: FieldPath) -> None:
        for index, condition in enumerate(conditions or ()):
            problems.extend(_check_condition(condition, (*at, index)))

    for name in ("conditions", "output_conditions"):
        in_list(owner.get(name), (*path, name))
    for name in ("condition_groups", "output_condition_groups"):
        for index, group in enumerate(owner.get(name) or ()):
            in_list(group, (*path, name, index))
    for name in ("blocked_by", "requires"):
        for index, call in enumerate(owner.get(name) or ()):
            problems.extend(_check_conditions(call, (*path, name, index)))

    return problems


def _check_names(rule: Mapping[str, Any], path: FieldPath) -> list[_Problem]:
    """A pattern in place of a name looks like it covers many tools or agents, and covers none."""
    if rule.get("enabled") is False:
        return []

    return [
        _Problem(
            (*path, field, index),
            f"is {_show(name)}. Veto matches {kind} names exactly,"
            f" so leave {field} out to cover every {kind}.",
        )
        for field, kind in (("tools", "tool"), ("agents", "agent"))
        if isinstance(rule.get(field), list)
        for index, name in enumerate(rule[field])
        if "*" in str(name)
    ]


def _check_meaning(rule: Mapping[str, Any], path: FieldPath) -> list[_Problem]:
    """Checks what the schema can't: that an enabled rule is able to match and to act."""
    if rule.get("enabled") is False:
        return []

    problems = _check_conditions(rule, path)
    if path[0] == "rules":
        if rule.get("rate_limits"):
            problems.append(
                _Problem((*path, "rate_limits"), "only works in the TypeScript SDK, so remove it.")
            )
        return problems

    metadata = rule.get("metadata")
    detector = metadata.get("detector") if isinstance(metadata, Mapping) else None
    if isinstance(detector, str) and detector.strip().lower() in _TYPESCRIPT_DETECTORS:
        problems.append(
            _Problem((*path, "metadata", "detector"), "only works in the TypeScript SDK, so remove the rule.")
        )
    elif rule.get("action") == "redact":
        groups = [rule.get("output_conditions") or [], *(rule.get("output_condition_groups") or [])]
        if not any(condition.get("operator") == "matches" for group in groups for condition in group):
            problems.append(
                _Problem(
                    path,
                    'A redact rule needs a condition with the operator "matches" to know what to remove.',
                )
            )
    return problems


def _describe(problem: _Problem, policy: Mapping[str, Any]) -> str:
    path = problem.path
    label = ""
    if len(path) > 1 and path[0] in ("rules", "output_rules") and isinstance(path[1], int):
        rule = policy[path[0]][path[1]]
        name = (rule.get("id") or rule.get("name")) if isinstance(rule, Mapping) else None
        kind = "rule" if path[0] == "rules" else "output rule"
        label = f"{kind} {path[1] + 1 if name is None else _show(str(name))}: "
        path = path[2:]

    field_name = "".join(
        f"[{part}]" if isinstance(part, int) else f".{part}" for part in path
    ).lstrip(".")
    return f"{label}{_show(field_name) + ' ' if field_name else ''}{problem.text}"


def describe_match(rule: Mapping[str, Any], context: Mapping[str, Any]) -> str:
    """Why a rule stops a call, naming the argument when it counted as past a limit because it isn't a number."""
    description, name = rule.get("description"), rule.get("name")
    reason = (
        description
        if isinstance(description, str)
        else f"Matched rule: {name if isinstance(name, str) else 'Unnamed Rule'}"
    )

    groups = [rule.get("conditions"), *(rule.get("condition_groups") or [])]
    conditions = [item for group in groups if isinstance(group, list) for item in group]
    for condition in conditions:
        if not isinstance(condition, Mapping) or condition.get("operator") not in _NUMBER_OPERATORS:
            continue
        compared = [condition.get("field")]
        if condition.get("operator") == "percent_of":
            compared.append(condition.get("reference"))
        for field_name in map(str, compared):
            problem = describe_unreadable_number(resolve_field_path(field_name, context))
            if problem is not None:
                return f"{reason} ({field_name} {problem})"
    return reason


def describe_unreadable_number(value: Any) -> Optional[str]:
    """Why a value that was sent can't be compared with a limit, or None when it can."""
    if not is_unreadable_number(value):
        return None
    if isinstance(value, str):
        return f"is {_show(value)}, which Veto can't read as a number"
    return "isn't a number"


def describe_load_error(problems: Sequence[str]) -> Optional[str]:
    """The reason every call is refused while rules can't be used, or None when they can."""
    if not problems:
        return None

    rest = len(problems) - 1
    more = (
        ""
        if rest == 0
        else f" There {'is 1 more problem' if rest == 1 else f'are {rest} more problems'} in the startup log."
    )
    return f"Veto couldn't load its rules. {problems[0]}{more}"


def report_load_error(problems: Sequence[str], mode: str, logger: Logger) -> None:
    """Logs every problem and what it means for tool calls in this mode."""
    if not problems:
        return

    effect = (
        f"tool calls run unchecked in {mode} mode"
        if mode in ("log", "shadow")
        else "it will refuse every tool call"
    )
    logger.error(f"Veto couldn't load its rules, so {effect} until this is fixed:")
    for problem in problems:
        logger.error(problem)


def _with_meaning(policy: Mapping[str, Any], found: list[_Problem]) -> RuleProblems:
    """Adds what the schema can't check. Output rules always run on this machine."""
    malformed = {problem.path[:2] for problem in found}

    def check_list(
        name: str, check_rule: Callable[[Mapping[str, Any], FieldPath], list[_Problem]]
    ) -> list[_Problem]:
        rules = policy.get(name)
        if not isinstance(rules, list) or (name,) in malformed:
            return []
        return [
            problem
            for index, rule in enumerate(rules)
            if (name, index) not in malformed
            for problem in check_rule(rule, (name, index))
        ]

    problems = [
        *found,
        *check_list("rules", _check_names),
        *check_list("output_rules", _check_names),
        *check_list("output_rules", _check_meaning),
    ]
    return RuleProblems(
        problems=[_describe(problem, policy) for problem in problems],
        local_problems=[_describe(problem, policy) for problem in check_list("rules", _check_meaning)],
        is_malformed=bool(found),
    )


def find_policy_problems(policy: Mapping[str, Any]) -> RuleProblems:
    """Checks a parsed rule file that has a version."""
    return _with_meaning(policy, _check(POLICY_IR_V1_SCHEMA, policy, (), False))


def find_rule_problems(rules: Any, output_rules: Any = None) -> RuleProblems:
    """Checks rules that come without a versioned file around them."""
    policy = {"rules": rules, "output_rules": [] if output_rules is None else output_rules}
    return _with_meaning(
        policy,
        [
            *_check_unversioned("rules", policy["rules"], _DEFINITIONS["Rule"]),
            *_check_unversioned("output_rules", policy["output_rules"], _DEFINITIONS["OutputRule"]),
        ],
    )


def keep_usable_rules(rules: Any, output_rules: Any) -> tuple[list[Any], list[Any]]:
    """Leaves out the rules that have a problem of their own.

    Strict mode refuses every call while there is one. Log and shadow modes go
    on, and there one unusable rule mustn't switch off the rules next to it.
    """

    def keep(items: Any, find: Callable[[Any], RuleProblems]) -> list[Any]:
        return [item for item in items if not find(item).problems] if isinstance(items, list) else []

    return (
        keep(rules, lambda rule: find_rule_problems([rule])),
        keep(output_rules, lambda rule: find_rule_problems([], [rule])),
    )


def _check_unversioned(name: str, rules: Any, definition: Schema) -> list[_Problem]:
    if rules is None:
        return [_Problem((name,), "is missing. Pass a list of rules, or an empty list if you want none.")]
    if not isinstance(rules, list):
        return [_Problem((name,), "must be a list of rules.")]

    fields: Mapping[str, Any] = definition["properties"]
    problems: list[_Problem] = []
    for index, rule in enumerate(rules):
        path = (name, index)
        if not isinstance(rule, Mapping):
            problems.append(_Problem(path, "must be a rule with an action."))
            continue
        if rule.get("enabled") is False:
            continue
        for key in _DECIDING_FIELDS:
            if key not in fields:
                continue
            if rule.get(key) is not None:
                problems.extend(_check(fields[key], rule[key], (*path, key), True))
            elif key == "action" and key in rule:
                problems.append(_Problem((*path, key), "is missing."))
    return problems


def _list_unapplied_settings(document: Mapping[str, Any]) -> dict[str, str]:
    """The settings the schema accepts and nothing applies, with what to use instead."""
    found: dict[str, str] = {}
    if document.get("economic") is not None:
        found["economic"] = (
            "To cap spending, move it to veto.config.yaml and check each call with veto.guard()."
        )
    if document.get("sessionConstraints") is not None:
        found["sessionConstraints"] = "Python has no setting for it yet."
    settings = document.get("settings")
    if isinstance(settings, Mapping) and settings.get("default_action") in _STOPPING_ACTIONS:
        found["settings.default_action"] = (
            "To block calls that match no rule, add a block rule with the condition"
            " { field: tool_name, operator: not_in, value: [the tools you allow] }."
        )
    return found


def find_unapplied_settings(
    document: Mapping[str, Any], with_pack: Optional[Mapping[str, Any]] = None
) -> tuple[list[str], list[str]]:
    """Finds settings that do nothing although whoever wrote them expects them to stop calls.

    Built-in policy packs have some as well. Nobody can edit those, so they come
    second, apart from the ones in the file itself.
    """
    own = _list_unapplied_settings(document)
    merged = document if with_pack is None else with_pack
    return (
        [f'"{name}" does nothing in a rule file, so remove it. {instead}' for name, instead in own.items()],
        [
            f'Policy pack {merged.get("extends")}: "{name}" does nothing in a rule file. {instead}'
            for name, instead in _list_unapplied_settings(merged).items()
            if name not in own
        ],
    )
