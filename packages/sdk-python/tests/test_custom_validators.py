"""What a validator written in code can and can't change about a call."""

from __future__ import annotations

from typing import Any, Optional

import pytest

from veto import ToolCallDeniedError, Veto
from veto.types.config import NamedValidator, ValidationResult

RULES = [
    {
        "id": "limit-transfers",
        "name": "Limit transfers",
        "action": "block",
        "tools": ["transfer_funds"],
        "conditions": [{"field": "arguments.amount", "operator": "greater_than", "value": 1000}],
    }
]


class TransferTool:
    name = "transfer_funds"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.handler = self._transfer

    async def _transfer(self, arguments: dict[str, Any]) -> str:
        self.calls.append(arguments)
        return "sent"


def validator(name: str, priority: Optional[int] = None, **result: Any) -> NamedValidator:
    options = {} if priority is None else {"priority": priority}
    return NamedValidator(name=name, validate=lambda context: ValidationResult(**result), **options)


ADD_NOTE = NamedValidator(
    name="add-note",
    validate=lambda context: ValidationResult(
        decision="modify", modified_arguments={**context.arguments, "note": "checked"}
    ),
)
LOWER_AMOUNT = validator("lower", priority=10, decision="modify", modified_arguments={"amount": 500})
NOTHING_TO_ADD = validator("has-nothing-to-add", decision="allow")


def create(*validators: NamedValidator, mode: str = "strict") -> Veto:
    return Veto.from_rules(rules=RULES, validators=list(validators), mode=mode, log_level="silent")  # type: ignore[arg-type]


async def test_cannot_switch_off_a_block_rule_by_changing_the_arguments() -> None:
    tool = TransferTool()

    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        await create(ADD_NOTE).wrap([tool])[0].handler({"amount": 12000})

    assert tool.calls == []


@pytest.mark.parametrize(
    ("validators", "amount", "received"),
    [
        ([ADD_NOTE, NOTHING_TO_ADD], 10, {"amount": 10, "note": "checked"}),
        ([LOWER_AMOUNT], 12000, {"amount": 500}),
        ([validator("clear", decision="modify", modified_arguments={})], 10, {}),
    ],
    ids=["added", "lowered before the rules", "removed"],
)
async def test_the_tool_gets_the_arguments_that_passed_every_check(
    validators: list[NamedValidator], amount: int, received: dict[str, Any]
) -> None:
    tool = TransferTool()

    await create(*validators).wrap([tool])[0].handler({"amount": amount})

    assert tool.calls == [received]


async def test_guard_checks_the_arguments_it_is_asked_about() -> None:
    result = await create(LOWER_AMOUNT).guard("transfer_funds", {"amount": 12000})

    assert result.decision == "deny"


async def test_can_refuse_a_call_after_an_earlier_validator_changed_it() -> None:
    tool = TransferTool()
    veto = create(ADD_NOTE, validator("never", decision="deny", reason="Never"))

    with pytest.raises(ToolCallDeniedError, match="Never"):
        await veto.wrap([tool])[0].handler({"amount": 10})

    assert tool.calls == []


@pytest.mark.parametrize("priority", [1, 90])
async def test_stops_the_tool_when_it_asks_for_approval(priority: int) -> None:
    tool = TransferTool()
    veto = create(validator("ask", priority, decision="require_approval", reason="Ask Yaz first"))

    with pytest.raises(ToolCallDeniedError, match="Approval required: Ask Yaz first"):
        await veto.wrap([tool])[0].handler({"amount": 10})

    assert tool.calls == []
    assert (await veto.guard("transfer_funds", {"amount": 10})).decision == "require_approval"


@pytest.mark.parametrize(
    ("ask", "amount", "recorded"),
    [
        (validator("ask", decision="require_approval"), 10, '"require_approval"'),
        (NOTHING_TO_ADD, 12000, "[LOG MODE] Would block"),
    ],
    ids=["asks for approval", "has nothing to add"],
)
async def test_log_mode_only_records(ask: NamedValidator, amount: int, recorded: str) -> None:
    tool = TransferTool()
    veto = create(ask, mode="log")

    assert await veto.wrap([tool])[0].handler({"amount": amount}) == "sent"

    assert recorded in veto.export_decisions("json")
