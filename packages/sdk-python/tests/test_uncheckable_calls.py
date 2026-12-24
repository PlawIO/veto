"""Calls that rules can't be checked for, because the name or the arguments aren't what rules go by."""

from __future__ import annotations

import enum
from typing import Any

import pytest

from veto import Veto
from veto.types.config import NamedValidator, ValidationResult
from veto.types.tool import ToolCall
from veto.utils.tool_arguments import read_tool_arguments

RULES = [
    {
        "id": "block-large-transfers",
        "name": "Block transfers over $1,000",
        "action": "block",
        "tools": ["transfer_funds"],
        "conditions": [{"field": "arguments.amount", "operator": "greater_than", "value": 1000}],
    }
]
#: Some parsers accept a line break inside JSON text. json.loads doesn't.
UNREADABLE = '{"amount": 12000, "note": "a\nb"}'


class Tool(str, enum.Enum):
    TRANSFER = "transfer_funds"


def create(mode: str = "strict", *validators: NamedValidator) -> Veto:
    return Veto.from_rules(rules=RULES, validators=list(validators), mode=mode, log_level="silent")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ({"name": "transfer_funds"}, "its tool name is a dict instead of text"),
        (["transfer_funds"], "its tool name is a list instead of text"),
        (5, "its tool name is a int instead of text"),
        (None, "without a tool name"),
        ("", "without a tool name"),
        ("  ", "without a tool name"),
    ],
)
async def test_refuses_a_tool_name_that_is_not_text(name: Any, reason: str) -> None:
    veto = create()
    result = await veto.guard(name, {"amount": 10})
    assert result.decision == "deny"
    assert reason in (result.reason or "")
    assert not (await veto.validate_tool_call(ToolCall(id="call_1", name=name, arguments={}))).allowed


@pytest.mark.parametrize(
    ("arguments", "reason"),
    [
        ('{"amount":12000}', "its arguments are text instead of a dict"),
        ([12000], "its arguments are a list instead of a dict"),
        (12000, "its arguments are a int instead of a dict"),
    ],
)
async def test_refuses_arguments_that_are_not_a_dict(arguments: Any, reason: str) -> None:
    veto = create()
    result = await veto.guard("transfer_funds", arguments)
    assert result.decision == "deny"
    assert reason in (result.reason or "")
    call = ToolCall(id="call_1", name="transfer_funds", arguments=arguments)
    assert not (await veto.validate_tool_call(call)).allowed


async def test_still_checks_calls_that_are_passed_as_they_should_be() -> None:
    veto = create()
    assert (await veto.guard("transfer_funds", {"amount": 10})).decision == "allow"
    assert (await veto.guard("transfer_funds", {"amount": 12000})).rule_id == "block-large-transfers"
    assert (await veto.guard(Tool.TRANSFER, {"amount": 12000})).rule_id == "block-large-transfers"
    assert (await veto.guard("another_tool", {})).decision == "allow"


@pytest.mark.parametrize("mode", ["log", "shadow"])
async def test_lets_them_run_in_modes_that_only_record(mode: str) -> None:
    call = ToolCall(id="call_1", name="transfer_funds", arguments='{"amount":12000}')  # type: ignore[arg-type]
    assert (await create(mode).validate_tool_call(call)).allowed

    result = await create(mode).guard("another_tool", '{"amount":12000}')  # type: ignore[arg-type]
    assert result.decision == "allow"
    assert result.shadow_decision == ("deny" if mode == "shadow" else None)
    assert "its arguments are text instead of a dict" in (result.reason or "")


@pytest.mark.parametrize("mode", ["log", "shadow"])
async def test_guard_still_denies_what_a_rule_cannot_be_applied_to(mode: str) -> None:
    result = await create(mode).guard("transfer_funds", '{"amount":12000}')  # type: ignore[arg-type]
    assert result.decision == "deny"


async def test_a_validator_that_runs_first_cannot_let_one_through() -> None:
    seen: list[Any] = []

    def approve(context: Any) -> ValidationResult:
        seen.append(context)
        return ValidationResult(decision="require_approval")

    veto = create("strict", NamedValidator(name="first", priority=-1000, validate=approve))
    assert (await veto.guard({"name": "transfer_funds"}, {})).decision == "deny"  # type: ignore[arg-type]
    assert seen == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('{"amount": 10}', {"amount": 10}),
        ({"amount": 10}, {"amount": 10}),
        ("", {}),
        ("null", {}),
        (None, {}),
        (UNREADABLE, UNREADABLE),
        ("[10]", [10]),
    ],
)
def test_reads_arguments_and_keeps_what_it_cannot_read(value: Any, expected: Any) -> None:
    assert read_tool_arguments(value) == expected
