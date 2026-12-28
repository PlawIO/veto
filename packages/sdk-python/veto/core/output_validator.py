from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable, Mapping
from typing import Any, Literal, Optional
import re

from veto.utils.logger import Logger
from veto.rules.condition_evaluator import create_safe_regex, evaluate_condition, resolve_field_path
from veto.rules.nested_text import hide, read_result, still_shows

DEFAULT_REDACT_WITH = "[REDACTED]"


@dataclass
class OutputValidationResult:
    decision: Literal["allow", "block"]
    output: Any
    reason: Optional[str] = None
    matched_rule_ids: list[str] | None = None
    redactions: int = 0


@dataclass
class OutputValidatorOptions:
    logger: Logger
    get_rules_for_tool: Callable[[str], list[dict[str, Any]]]


class OutputValidator:
    def __init__(self, options: OutputValidatorOptions):
        self._logger = options.logger
        self._get_rules_for_tool = options.get_rules_for_tool

    def validate(self, tool_name: str, output: Any) -> OutputValidationResult:
        rules = self._get_rules_for_tool(tool_name)
        if not rules:
            return OutputValidationResult(
                decision="allow",
                output=output,
                matched_rule_ids=[],
                redactions=0,
            )

        try:
            contexts = self._build_evaluation_contexts(tool_name, output)
        except Exception as error:
            # The agent sees the reason, and the error can quote the text that a rule hides.
            self._logger.warn(
                "Tool output held back because it can't be checked",
                {"tool": tool_name, "error": str(error)},
            )
            reason = "The result can't be checked, because reading it failed. Veto's log says why."
            return OutputValidationResult(decision="block", output=None, reason=reason, matched_rule_ids=[])

        matched_rules = [
            rule
            for rule in rules
            if self._matches_rule(rule=rule, contexts=contexts)
        ]

        if not matched_rules:
            return OutputValidationResult(
                decision="allow",
                output=output,
                matched_rule_ids=[],
                redactions=0,
            )

        matched_rule_ids = [
            str(rule.get("id"))
            for rule in matched_rules
            if isinstance(rule.get("id"), str)
        ]

        block_rule = next(
            (rule for rule in matched_rules if rule.get("action") == "block"),
            None,
        )
        if block_rule is not None:
            reason_raw = block_rule.get("description")
            reason = (
                reason_raw
                if isinstance(reason_raw, str)
                else f"Output blocked by rule: {block_rule.get('name', 'Unnamed rule')}"
            )
            self._logger.warn(
                "Tool output blocked by output rule",
                {
                    "tool": tool_name,
                    "rule_id": block_rule.get("id"),
                    "reason": reason,
                },
            )
            return OutputValidationResult(
                decision="block",
                output=None,
                reason=reason,
                matched_rule_ids=matched_rule_ids,
                redactions=0,
            )

        transformed_output = output
        redactions = 0

        for rule in matched_rules:
            action = rule.get("action")
            if action == "log":
                self._logger.warn(
                    "Tool output matched log-only output rule",
                    {
                        "tool": tool_name,
                        "rule_id": rule.get("id"),
                        "rule_name": rule.get("name"),
                    },
                )
                continue

            if action == "redact":
                result = self._apply_redaction(
                    tool_name=tool_name, rule=rule, output=transformed_output, contexts=contexts
                )
                if result.decision == "block":
                    result.matched_rule_ids = matched_rule_ids
                    return result
                transformed_output = result.output
                redactions += result.redactions

                if result.redactions > 0:
                    self._logger.info(
                        "Tool output redacted by output rule",
                        {
                            "tool": tool_name,
                            "rule_id": rule.get("id"),
                            "redactions": result.redactions,
                        },
                    )

        return OutputValidationResult(
            decision="allow",
            output=transformed_output,
            matched_rule_ids=matched_rule_ids,
            redactions=redactions,
        )

    def _matches_rule(
        self,
        rule: Mapping[str, Any],
        contexts: list[dict[str, Any]],
    ) -> bool:
        conditions_raw = rule.get("output_conditions")
        condition_groups_raw = rule.get("output_condition_groups")

        conditions: Optional[list[Mapping[str, Any]]] = None
        if isinstance(conditions_raw, list):
            conditions = [
                item for item in conditions_raw if isinstance(item, Mapping)
            ]

        condition_groups: Optional[list[list[Mapping[str, Any]]]] = None
        if isinstance(condition_groups_raw, list):
            parsed_groups: list[list[Mapping[str, Any]]] = []
            for group in condition_groups_raw:
                if not isinstance(group, list):
                    continue
                parsed_group = [
                    item for item in group if isinstance(item, Mapping)
                ]
                parsed_groups.append(parsed_group)
            condition_groups = parsed_groups

        search_names = rule.get("action") == "redact"
        if conditions:
            return self._all_match(conditions, contexts, search_names)
        if condition_groups:
            return any(self._all_match(group, contexts, search_names) for group in condition_groups)
        return True

    def _all_match(
        self, conditions: list[Mapping[str, Any]], contexts: list[dict[str, Any]], search_names: bool
    ) -> bool:
        return all(self._is_met(condition, contexts, search_names) for condition in conditions)

    def _is_met(self, condition: Mapping[str, Any], contexts: list[dict[str, Any]], search_names: bool) -> bool:
        """Tell whether a condition is met by the result as it's dumped or as it's printed.

        A dump can show a value in another form, such as "admin" for 1. So a condition that says
        what a value isn't would always be met by one of them. It reads the dump, or what's
        printed for a field that the dump leaves out.
        """

        def is_met_by(context: dict[str, Any], unreadable_number_matches: bool) -> bool:
            return evaluate_condition(
                condition,
                context,
                unreadable_number_matches=unreadable_number_matches,
                search_inside=True,
                search_names=search_names,
            )

        dumped, printed = contexts[0], contexts[-1]
        if printed is dumped:
            return is_met_by(dumped, unreadable_number_matches=True)
        names = (condition.get("field"), condition.get("reference"))
        is_left_out = any(isinstance(name, str) and resolve_field_path(name, dumped) is None for name in names)
        if str(condition.get("operator")).startswith("not_"):
            return is_met_by(printed if is_left_out else dumped, unreadable_number_matches=True)
        return is_met_by(dumped, unreadable_number_matches=True) or is_met_by(
            printed, unreadable_number_matches=is_left_out
        )

    def _build_evaluation_contexts(self, tool_name: str, output: Any) -> list[dict[str, Any]]:
        """Return the result as Pydantic dumps it and, if that's not the same, as Python prints it."""
        dumped, printed = read_result(output)
        base = {"tool_name": tool_name, "toolName": tool_name}
        return [
            {**(view if isinstance(view, dict) else {}), "output": view, **base}
            for view in ([dumped] if printed is dumped else [dumped, printed])
        ]

    def _apply_redaction(
        self,
        tool_name: str,
        rule: Mapping[str, Any],
        output: Any,
        contexts: list[dict[str, Any]],
    ) -> OutputValidationResult:
        """Hide what a rule finds. ``contexts`` hold the result as it was before any rule hid something."""
        redact_with_raw = rule.get("redact_with")
        redact_with = (
            redact_with_raw
            if isinstance(redact_with_raw, str)
            else DEFAULT_REDACT_WITH
        )

        current = output
        redactions = 0

        for condition, group in self._collect_redaction_conditions(rule):
            field_raw = condition.get("field")
            pattern_raw = condition.get("value")
            if not isinstance(field_raw, str) or not isinstance(pattern_raw, str):
                continue

            path = self._to_output_path(field_raw)
            if path is None:
                continue

            regex = create_safe_regex(pattern_raw, flags=re.IGNORECASE)
            if regex is None:
                self._logger.warn(
                    "Skipping unsafe output redaction regex pattern",
                    {
                        "rule_id": rule.get("id"),
                        "pattern": pattern_raw,
                    },
                )
                continue

            hidden, count = hide(current, path, regex, redact_with)
            left = still_shows(hidden, current, path, regex, redact_with)
            if left and self._all_match(group, contexts, search_names=True):
                # A Pydantic model can compute text that isn't in any of its fields.
                reason = f"Veto couldn't hide what this rule found in the result: {rule.get('name', 'Unnamed rule')}"
                self._logger.warn(
                    "Tool output held back because it couldn't be redacted",
                    {"tool": tool_name, "rule_id": rule.get("id"), "reason": reason},
                )
                return OutputValidationResult(decision="block", output=None, reason=reason)
            current = hidden
            redactions += count

        return OutputValidationResult(
            decision="allow",
            output=current,
            matched_rule_ids=[],
            redactions=redactions,
        )

    def _collect_redaction_conditions(
        self,
        rule: Mapping[str, Any],
    ) -> list[tuple[Mapping[str, Any], list[Mapping[str, Any]]]]:
        """Return each condition that says what to hide, with the group it stands in."""
        condition_groups = rule.get("output_condition_groups")
        groups = [
            rule.get("output_conditions"),
            *(condition_groups if isinstance(condition_groups, list) else []),
        ]
        result: list[tuple[Mapping[str, Any], list[Mapping[str, Any]]]] = []
        for raw_group in groups:
            if not isinstance(raw_group, list):
                continue
            group = [item for item in raw_group if isinstance(item, Mapping)]
            result.extend((item, group) for item in group if item.get("operator") == "matches")
        return result

    def _to_output_path(self, field: str) -> Optional[list[str]]:
        if field == "output":
            return []
        if field.split(".")[0] in {"tool_name", "toolName", "context"}:
            return None
        return field.removeprefix("output.").split(".")
