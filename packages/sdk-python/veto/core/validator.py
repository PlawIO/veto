"""
Validation engine for tool calls.

This module handles running validators and aggregating their results.
"""

from collections.abc import Callable, Mapping
from typing import Any, Optional, Union
from dataclasses import dataclass, field, replace
import inspect
import time

from veto.core.passed_arguments import (
    MAX_CHECKS,
    PassedArguments,
    describe_constant_change,
    describe_unapproved_change,
    serialize,
)
from veto.types.config import (
    NamedValidator,
    ValidationContext,
    ValidationResult,
    Validator,
    normalize_validator,
)
from veto.utils.logger import Logger
from veto.utils.plain import to_plain

_DECISIONS = ("allow", "deny", "modify", "require_approval")


@dataclass
class ValidationEngineOptions:
    """Options for the validation engine."""

    logger: Logger
    default_decision: str = "allow"
    #: Name of the validator that checks the rules. It runs once more when the arguments changed after it.
    rule_validator: Optional[str] = None
    #: True in the modes that never stop a tool.
    only_records: bool = False
    #: Returns every name that a tool goes by.
    get_tool_names: Callable[[str], list[str]] = lambda tool_name: [tool_name]


@dataclass
class ValidatorResult:
    """Result from an individual validator."""

    validator_name: str
    result: ValidationResult
    duration_ms: float


class ApprovedResult(ValidationResult):
    """The answer for a call that a person approved, with the arguments it had then."""


@dataclass
class AggregatedValidationResult:
    """Result of running all validators."""

    final_result: ValidationResult
    validator_results: list[ValidatorResult]
    total_duration_ms: float
    #: The arguments that were checked last, with every change validators made.
    #: The tool has to run with these.
    final_arguments: dict[str, Any]
    #: False once the arguments aren't what was checked any more. Always true in log and shadow mode.
    is_current: Callable[[], bool] = field(default=lambda: True, repr=False, compare=False)


class _CheckedArguments:
    """The arguments the rules saw. Validators may change them in place, so what counts is their text."""

    def __init__(self, arguments: Any):
        self._arguments = arguments
        self._text = serialize(arguments)

    def differ_from(self, arguments: Any) -> bool:
        if self._text is None:
            return arguments is not self._arguments
        return self._text != serialize(arguments)


def _describe_answer(answer: Any) -> str:
    if answer is None:
        return "nothing"
    if hasattr(answer, "decision"):
        decision = answer.decision
        return "the decision " + (f'"{decision}"' if isinstance(decision, str) else repr(decision))
    text = repr(answer)
    return f"{text[:200]}..." if len(text) > 200 else text


class ValidationEngine:
    """Validation engine that runs multiple validators in sequence."""

    def __init__(self, options: ValidationEngineOptions):
        self._validators: list[NamedValidator] = []
        self._logger = options.logger
        self._default_decision = options.default_decision
        self._rule_validator = options.rule_validator
        self._only_records = options.only_records
        self._get_tool_names = options.get_tool_names

    def add_validator(
        self, validator: Union[Validator, NamedValidator]
    ) -> None:
        """
        Add a validator to the engine.

        Args:
            validator: Validator function or named validator
        """
        normalized = normalize_validator(validator, len(self._validators))
        self._validators.append(normalized)
        self._sort_validators()
        self._logger.debug(
            "Validator added",
            {
                "name": normalized.name,
                "priority": normalized.priority,
                "total_validators": len(self._validators),
            },
        )

    def add_validators(
        self, validators: list[Union[Validator, NamedValidator]]
    ) -> None:
        """
        Add multiple validators at once.

        Args:
            validators: Array of validators to add
        """
        for validator in validators:
            normalized = normalize_validator(validator, len(self._validators))
            self._validators.append(normalized)
        self._sort_validators()
        self._logger.debug(
            "Validators added",
            {
                "count": len(validators),
                "total_validators": len(self._validators),
            },
        )

    def remove_validator(self, name: str) -> bool:
        """
        Remove a validator by name.

        Args:
            name: Name of the validator to remove

        Returns:
            True if the validator was found and removed
        """
        for i, v in enumerate(self._validators):
            if v.name == name:
                self._validators.pop(i)
                self._logger.debug("Validator removed", {"name": name})
                return True
        return False

    def clear_validators(self) -> None:
        """Clear all validators."""
        self._validators.clear()
        self._logger.debug("All validators cleared")

    def get_validators(self) -> list[NamedValidator]:
        """Get the current list of validators."""
        return list(self._validators)

    async def validate(
        self, context: ValidationContext, passed: Optional[PassedArguments] = None
    ) -> AggregatedValidationResult:
        """
        Run all applicable validators for a tool call.

        Validators run in priority order. If any validator returns 'deny',
        validation stops immediately and returns the denial. When a validator
        changes the arguments after the rules ran, the rules check them again.
        When the program changes them, every validator does, unless a person had
        already approved the call. Then it's refused.

        Args:
            context: Validation context
            passed: The arguments as the program passes them, when ``context``
                holds a copy

        Returns:
            Aggregated validation result
        """
        start_time = time.perf_counter()
        validator_results: list[ValidatorResult] = []

        # Get validators that apply to this tool
        applicable_validators = self._get_applicable_validators(
            context.tool_name
        )

        self._logger.debug(
            "Starting validation",
            {
                "tool_name": context.tool_name,
                "call_id": context.call_id,
                "validator_count": len(applicable_validators),
            },
        )

        # If no validators, return default decision
        if len(applicable_validators) == 0:
            from veto.types.config import ValidationDecision
            decision: ValidationDecision = "allow" if self._default_decision == "allow" else "deny"
            default_result = ValidationResult(decision=decision)
            self._logger.debug(
                "No applicable validators, using default decision",
                {"decision": self._default_decision},
            )
            return AggregatedValidationResult(
                final_result=default_result,
                validator_results=[],
                total_duration_ms=(time.perf_counter() - start_time) * 1000,
                final_arguments=context.arguments,
            )

        for checks in range(1, MAX_CHECKS + 1):
            final_result, final_arguments = await self._run_all(
                applicable_validators, context, passed, validator_results
            )
            if (
                passed is None
                or self._only_records
                or final_result.decision == "deny"
                or not passed.have_changed()
            ):
                break
            if checks == MAX_CHECKS:
                final_result = self._refuse(context, describe_constant_change(context.tool_name))
                break
            context = replace(context, arguments=to_plain(passed.read_again()))

        if passed is not None and not self._only_records and final_result.decision != "deny":
            problem = passed.find_problem(final_arguments)
            if problem is not None:
                final_result = self._refuse(context, problem)

        checked = _CheckedArguments(final_arguments)

        def is_current() -> bool:
            if self._only_records:
                return True
            return not (passed and passed.have_changed()) and not checked.differ_from(final_arguments)

        total_duration_ms = (time.perf_counter() - start_time) * 1000

        self._logger.debug(
            "Validation complete",
            {
                "tool_name": context.tool_name,
                "call_id": context.call_id,
                "final_decision": final_result.decision,
                "total_duration_ms": round(total_duration_ms, 2),
            },
        )

        return AggregatedValidationResult(
            final_result=final_result,
            validator_results=validator_results,
            total_duration_ms=total_duration_ms,
            final_arguments=final_arguments,
            is_current=is_current,
        )

    async def _run_all(
        self,
        validators: list[NamedValidator],
        context: ValidationContext,
        passed: Optional[PassedArguments],
        validator_results: list[ValidatorResult],
    ) -> tuple[ValidationResult, dict[str, Any]]:
        """Run every validator once, and the rules again for as long as the arguments changed after them."""
        is_guard = context.source == "guard"
        final_result = ValidationResult(decision="allow")
        approval: Optional[ValidationResult] = None
        current_context = context
        checked_by_rules: Optional[_CheckedArguments] = None

        async def run(validator: NamedValidator) -> ValidationResult:
            result = await self._run_validator(validator, current_context, validator_results)
            if isinstance(result, ApprovedResult) and passed is not None and passed.have_changed():
                return self._refuse(context, describe_unapproved_change(context.tool_name))
            return result

        # Run validators in sequence
        for validator in validators:
            if validator.name == self._rule_validator:
                checked_by_rules = _CheckedArguments(current_context.arguments)

            result = await run(validator)

            if result.decision == "deny":
                # Stop on first denial
                final_result = result
                break
            elif result.decision == "require_approval":
                if approval is None:
                    approval = result
                # Whoever calls guard() can ask for the approval, so a later
                # denial has to reach them first.
                if not is_guard:
                    break
            elif (
                result.decision == "modify"
                and result.modified_arguments is not None
            ):
                # Update context with modified arguments for next validator
                current_context = replace(
                    current_context, arguments=result.modified_arguments
                )
                final_result = result
            elif result.decision == "allow" and (
                result.reason is not None or result.metadata is not None
            ):
                # Continue to next validator
                final_result = result

        if is_guard:
            # Whoever calls guard() never sees what a validator returned, and
            # runs the tool with their own arguments.
            current_context = context

        rules = next((item for item in validators if item.name == self._rule_validator), None)
        checks = 1
        while (
            rules is not None
            and checked_by_rules is not None
            and final_result.decision != "deny"
            and (not self._only_records if is_guard else approval is None)
            and checked_by_rules.differ_from(current_context.arguments)
        ):
            if checks == MAX_CHECKS:
                if not self._only_records:
                    final_result = self._refuse(context, describe_constant_change(context.tool_name))
                break
            checks += 1
            checked_by_rules = _CheckedArguments(current_context.arguments)
            result = await run(rules)
            if result.decision == "require_approval":
                approval = approval or result
            elif result.decision != "allow" or (
                result.metadata is not None
                and result.metadata.get("blocked_in_strict_mode") is True
            ):
                final_result = result

        if approval is not None and final_result.decision != "deny":
            final_result = approval
        return final_result, current_context.arguments

    def _refuse(self, context: ValidationContext, reason: str) -> ValidationResult:
        self._logger.warn(
            "Tool call denied because its arguments changed",
            {"tool_name": context.tool_name, "call_id": context.call_id, "reason": reason},
        )
        return ValidationResult(decision="deny", reason=reason)

    async def _run_validator(
        self,
        validator: NamedValidator,
        context: ValidationContext,
        validator_results: list[ValidatorResult],
    ) -> ValidationResult:
        validator_start = time.perf_counter()

        try:
            # Handle both sync and async validators
            answer = validator.validate(context)
            if inspect.isawaitable(answer):
                answer = await answer
            result = self._read_answer(validator.name, answer, context)

            duration_ms = (time.perf_counter() - validator_start) * 1000

            validator_results.append(
                ValidatorResult(
                    validator_name=validator.name,
                    result=result,
                    duration_ms=duration_ms,
                )
            )

            self._logger.debug(
                "Validator completed",
                {
                    "validator_name": validator.name,
                    "decision": result.decision,
                    "duration_ms": round(duration_ms, 2),
                },
            )

            if result.decision in ("deny", "require_approval"):
                self._logger.info(
                    "Tool call denied by validator"
                    if result.decision == "deny"
                    else "Tool call requires approval by validator",
                    {
                        "tool_name": context.tool_name,
                        "call_id": context.call_id,
                        "validator": validator.name,
                        "reason": result.reason,
                    },
                )

            return result

        except Exception as error:
            duration_ms = (time.perf_counter() - validator_start) * 1000
            error_message = str(error)

            self._logger.error(
                "Validator threw an error",
                {
                    "validator_name": validator.name,
                    "tool_name": context.tool_name,
                    "call_id": context.call_id,
                },
                error,
            )

            # Treat validator errors as denials for safety
            validator_results.append(
                ValidatorResult(
                    validator_name=validator.name,
                    result=ValidationResult(
                        decision="deny",
                        reason=f"Validator error: {error_message}",
                    ),
                    duration_ms=duration_ms,
                )
            )

            return ValidationResult(
                decision="deny",
                reason=f'Validator "{validator.name}" threw an error: {error_message}',
            )

    def _read_answer(
        self, validator_name: str, answer: Any, context: ValidationContext
    ) -> ValidationResult:
        """Turn what a validator returned into a decision. An answer Veto doesn't know refuses the call."""
        if getattr(answer, "decision", None) in _DECISIONS:
            if isinstance(answer, ValidationResult):
                return answer
            return ValidationResult(
                decision=answer.decision,
                reason=answer.reason,
                modified_arguments=answer.modified_arguments,
                metadata=answer.metadata,
            )

        own_reason = (
            answer.get("reason") if isinstance(answer, Mapping) else getattr(answer, "reason", None)
        )
        reason = (
            f'Validator "{validator_name}" returned {_describe_answer(answer)}, so Veto can\'t tell '
            "whether it allows this call. It has to return a ValidationResult whose decision is "
            '"allow", "deny", "modify" or "require_approval".'
            + (f" The validator's reason: {own_reason}" if isinstance(own_reason, str) and own_reason else "")
        )
        if not self._only_records:
            return ValidationResult(decision="deny", reason=reason)

        self._logger.warn(
            "Tool call would be blocked because a validator's answer can't be read",
            {"tool_name": context.tool_name, "call_id": context.call_id, "reason": reason},
        )
        return ValidationResult(decision="allow")

    def _sort_validators(self) -> None:
        """Sort validators by priority (lower runs first).

        ``v.priority or 100`` would treat ``priority=0`` as falsy and silently
        sort that validator as if it had priority 100 — surprising behaviour
        for callers who set 0 to mean "run me first". Use an explicit
        ``is None`` check instead.
        """
        self._validators.sort(
            key=lambda v: v.priority if v.priority is not None else 100,
        )

    def _get_applicable_validators(
        self, tool_name: str
    ) -> list[NamedValidator]:
        """Get validators that apply to a specific tool."""
        result = []
        for validator in self._validators:
            # If no filter specified, validator applies to all tools
            if not validator.tool_filter or len(validator.tool_filter) == 0:
                result.append(validator)
            # Check if tool name is in the filter list
            elif any(name in validator.tool_filter for name in self._get_tool_names(tool_name)):
                result.append(validator)
        return result


def create_passthrough_validator() -> NamedValidator:
    """
    Create a simple validator that always allows.
    Useful as a placeholder or for testing.
    """
    return NamedValidator(
        name="passthrough",
        description="Allows all tool calls without validation",
        priority=1000,  # Run last
        validate=lambda ctx: ValidationResult(decision="allow"),
    )


def create_blocklist_validator(
    tool_names: list[str], reason: str = "Tool is blocked"
) -> NamedValidator:
    """
    Create a validator that denies specific tools.

    Args:
        tool_names: Names of tools to deny
        reason: Reason for denial
    """
    return NamedValidator(
        name="blocklist",
        description=f"Blocks tools: {', '.join(tool_names)}",
        priority=1,  # Run first
        tool_filter=tool_names,
        validate=lambda ctx: ValidationResult(
            decision="deny",
            reason=f"{reason}: {ctx.tool_name}",
        ),
    )


def create_allowlist_validator(
    tool_names: list[str], reason: str = "Tool is not in allowlist"
) -> NamedValidator:
    """
    Create a validator that only allows specific tools.

    Args:
        tool_names: Names of tools to allow
        reason: Reason for denial of other tools
    """
    tool_set = set(tool_names)

    def validate(ctx: ValidationContext) -> ValidationResult:
        if ctx.tool_name in tool_set:
            return ValidationResult(decision="allow")
        return ValidationResult(
            decision="deny",
            reason=f"{reason}: {ctx.tool_name}",
        )

    return NamedValidator(
        name="allowlist",
        description=f"Only allows tools: {', '.join(tool_names)}",
        priority=1,  # Run first
        validate=validate,
    )
