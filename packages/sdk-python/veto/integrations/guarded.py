"""What the ready-made helpers share: each asks veto.guard() before a tool runs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

from veto.core.interceptor import ToolCallDeniedError, deny_late_change
from veto.core.passed_arguments import MAX_CHECKS, PassedArguments, describe_constant_change
from veto.core.tool_functions import ApprovedCall
from veto.types.config import ValidationResult
from veto.utils.id import generate_tool_call_id
from veto.utils.plain import to_plain

if TYPE_CHECKING:
    from veto.core.veto import GuardResult, Veto


def get_refusal(veto: "Veto", result: "GuardResult") -> Optional[str]:
    """Say why a call can't run, or return None when it can.

    Nobody can approve a call while a helper holds it, so one that needs an
    approval is refused. Log mode still runs it, because it only records.
    """
    if result.decision == "allow" or result.shadow is True:
        return None
    if result.decision == "deny":
        return result.reason or "Policy violation"
    if getattr(veto, "_only_records", False):
        return None
    return f"Approval required: {result.reason}" if result.reason else "Approval required"


async def guard_or_raise(
    veto: "Veto", tool_name: str, arguments: dict[str, Any], passed: PassedArguments, _wrapped_call_id: str
) -> ApprovedCall:
    """Return the call when it may run, and raise when it may not."""
    only_records = getattr(veto, "_only_records", False)
    call_id = generate_tool_call_id()

    def confirm() -> None:
        if not only_records and passed.have_changed():
            raise deny_late_change(tool_name, call_id)

    for _ in range(MAX_CHECKS):
        # A validator may write into these, and the tool has to get what it wrote.
        checked = to_plain(arguments)
        result = await veto.guard(tool_name, checked)
        refusal = get_refusal(veto, result)
        if refusal is not None:
            metadata = {
                name: value
                for name, value in (
                    ("rule_id", result.rule_id),
                    ("severity", result.severity),
                    ("approval_id", result.approval_id),
                )
                if value is not None
            }
            raise ToolCallDeniedError(
                tool_name, call_id, ValidationResult(decision="deny", reason=refusal, metadata=metadata or None)
            )
        if only_records or not passed.have_changed():
            return ApprovedCall(checked, confirm)
        arguments = passed.read_again()

    raise ToolCallDeniedError(
        tool_name, call_id, ValidationResult(decision="deny", reason=describe_constant_change(tool_name))
    )


def return_unchanged(_tool_name: str, output: Any) -> Any:
    """These helpers check calls. Output rules need wrap() or protect()."""
    return output
