"""What a require_payment rule decides, and what it leaves to the other rules."""

from __future__ import annotations

from typing import Any, Optional

import pytest

from veto import ToolCallDeniedError, Veto

BUDGET = {"budgets": [{"scope": "session", "limit": 50, "currency": "USD", "window": "session"}]}


class ImageTool:
    name = "generate_image"

    def __init__(self) -> None:
        self.calls = 0
        self.handler = self._generate

    async def _generate(self, arguments: dict[str, Any]) -> str:
        self.calls += 1
        return "done"


def rule(action: str, **fields: Any) -> dict[str, Any]:
    return {"id": action, "name": action, "action": action, "tools": ["generate_image"], **fields}


def payment(amount: float = 5) -> dict[str, Any]:
    return rule("require_payment", payment={"protocol": "x402", "amount": amount, "currency": "USD"})


def create(*rules: dict[str, Any], budget: Optional[dict[str, Any]] = BUDGET, mode: str = "strict") -> Veto:
    return Veto.from_rules(rules=list(rules), economic_policy=budget, mode=mode, log_level="silent")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "rules", [(payment(), rule("block")), (rule("block"), payment())], ids=["payment first", "block first"]
)
async def test_a_paid_call_still_has_to_pass_the_block_rules(rules: tuple[dict[str, Any], ...]) -> None:
    tool = ImageTool()

    with pytest.raises(ToolCallDeniedError, match="Matched rule: block"):
        await create(*rules).wrap([tool])[0].handler({})

    assert tool.calls == 0
    assert (await create(*rules).guard("generate_image", {})).rule_id == "block"


@pytest.mark.parametrize(
    "rules",
    [(payment(), rule("require_approval")), (rule("require_approval"), payment())],
    ids=["payment first", "approval first"],
)
async def test_a_paid_call_still_needs_its_approval(rules: tuple[dict[str, Any], ...]) -> None:
    tool = ImageTool()

    with pytest.raises(ToolCallDeniedError, match="Approval required: Matched rule: require_approval"):
        await create(*rules).wrap([tool])[0].handler({})

    assert tool.calls == 0
    assert (await create(*rules).guard("generate_image", {})).decision == "require_approval"


async def test_guard_denies_an_unpaid_call_that_also_needs_an_approval() -> None:
    result = await create(rule("require_approval"), payment(60)).guard("generate_image", {})

    assert (result.decision, result.reason) == ("deny", "budget_exceeded")


@pytest.mark.parametrize("others", [(), (rule("allow"),), (rule("warn"),)], ids=["alone", "allow", "warn"])
async def test_a_paid_call_that_no_other_rule_stops_is_allowed_by_the_payment_rule(
    others: tuple[dict[str, Any], ...],
) -> None:
    for rules in ((payment(), *others), (*others, payment())):
        result = await create(*rules).guard("generate_image", {})

        assert (result.decision, result.rule_id) == ("allow", "require_payment")
        assert result.reason == "Payment gate passed: require_payment"


@pytest.mark.parametrize("mode", ["log", "shadow"])
@pytest.mark.parametrize(
    ("budget", "amount", "reason"),
    [
        (None, 5, "Payment required but no payment provider configured"),
        (BUDGET, 60, "budget_exceeded"),
    ],
    ids=["no budget", "over the budget"],
)
async def test_an_unpaid_call_only_gets_recorded_in_the_modes_that_never_stop_a_tool(
    mode: str, budget: Optional[dict[str, Any]], amount: float, reason: str
) -> None:
    tool = ImageTool()
    veto = create(payment(amount), budget=budget, mode=mode)

    assert await veto.wrap([tool])[0].handler({}) == "done"

    assert tool.calls == 1
    recorded = veto.export_decisions("json")
    assert reason in recorded
    assert ("[LOG MODE] Would block" in recorded) == (mode == "log")
