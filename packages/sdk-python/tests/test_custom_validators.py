"""What a validator written in code can and can't change about a call."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any, Optional

import pytest

from veto import ToolCallDeniedError, Veto
from veto.types.config import NamedValidator, ValidationContext, ValidationResult
from veto.types.tool import ToolCall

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


@pytest.mark.parametrize(
    ("arguments", "prepare"),
    [
        ({"price": 100, "quantity": 50}, lambda given: given["price"] * given["quantity"]),
        ({"amount": 900}, lambda given: given["amount"] + 200),
    ],
    ids=["works out the amount", "adds a fee"],
)
async def test_guard_checks_what_a_validator_prepares_for_the_rules(
    arguments: dict[str, Any], prepare: Callable[[dict[str, Any]], int]
) -> None:
    prepares = NamedValidator(
        name="prepare",
        priority=10,
        validate=lambda context: ValidationResult(
            decision="modify", modified_arguments={**context.arguments, "amount": prepare(context.arguments)}
        ),
    )

    assert (await create(prepares).guard("transfer_funds", arguments)).decision == "deny"


async def test_a_later_validator_sees_what_an_earlier_one_prepared_in_guard_too() -> None:
    seen: list[dict[str, Any]] = []

    def look(context: ValidationContext) -> ValidationResult:
        seen.append(context.arguments)
        return ValidationResult(decision="allow")

    prepares = validator("prepare", priority=10, decision="modify", modified_arguments={"amount": 700})
    veto = create(prepares, NamedValidator(name="look", validate=look))

    assert (await veto.guard("transfer_funds", {"cents": 70000})).decision == "allow"
    assert seen == [{"amount": 700}]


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


def writes(amount: Any, priority: Optional[int] = None) -> NamedValidator:
    """Changes the arguments in place and has nothing against the call."""
    options = {} if priority is None else {"priority": priority}

    def validate(context: Any) -> ValidationResult:
        context.arguments["amount"] = amount
        return ValidationResult(decision="allow")

    return NamedValidator(name="writes", validate=validate, **options)


RAISE_AMOUNT = validator("raise", decision="modify", reason="Rounded up", modified_arguments={"amount": 5000})


@pytest.mark.parametrize("change", [RAISE_AMOUNT, writes(5000)], ids=["modify", "in place"])
async def test_the_rules_check_what_a_validator_changed_after_them(change: NamedValidator) -> None:
    tool = TransferTool()

    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        await create(change).wrap([tool])[0].handler({"amount": 10})

    assert tool.calls == []


@pytest.mark.parametrize("change", [RAISE_AMOUNT, writes(5000)], ids=["modify", "in place"])
async def test_an_approval_rule_applies_to_what_a_validator_changed_after_it(change: NamedValidator) -> None:
    tool = TransferTool()
    veto = Veto.from_rules(
        rules=[{**RULES[0], "action": "require_approval"}], validators=[change], log_level="silent"
    )

    with pytest.raises(ToolCallDeniedError, match="Approval required: Matched rule: Limit transfers"):
        await veto.wrap([tool])[0].handler({"amount": 10})

    assert tool.calls == []


@pytest.mark.parametrize("change", [RAISE_AMOUNT, writes(5000)], ids=["modify", "in place"])
@pytest.mark.parametrize("mode", ["log", "shadow"])
async def test_the_record_shows_that_strict_mode_would_stop_the_changed_call(
    mode: str, change: NamedValidator
) -> None:
    tool = TransferTool()
    veto = create(change, mode=mode)

    assert await veto.wrap([tool])[0].handler({"amount": 10}) == "sent"

    assert tool.calls == [{"amount": 5000}]
    recorded = veto.export_decisions("json")
    assert "Matched rule: Limit transfers" in recorded
    assert ("[LOG MODE] Would block" in recorded) == (mode == "log")


async def test_keeps_the_validators_answer_when_the_rules_have_nothing_against_the_change() -> None:
    lower = validator("lower", decision="modify", reason="Rounded down", modified_arguments={"amount": 9})

    result = await create(lower).validate_tool_call(ToolCall(id="1", name="transfer_funds", arguments={"amount": 10}))

    assert (result.validation_result.decision, result.validation_result.reason) == ("modify", "Rounded down")
    assert result.final_arguments == {"amount": 9}


@pytest.mark.parametrize(
    ("change", "times"),
    [(NOTHING_TO_ADD, 1), (writes(10), 1), (writes(11), 2), (ADD_NOTE, 2)],
    ids=["no change", "same value written", "in place", "modify"],
)
async def test_the_rules_run_again_only_when_the_arguments_changed(change: NamedValidator, times: int) -> None:
    class Model:
        calls = 0

        def evaluate(self, call: Any, rules: Any) -> dict[str, Any]:
            self.calls += 1
            return {"decision": "pass"}

    model = Model()
    veto = Veto.from_rules(
        rules=RULES,
        validators=[change],
        validation_mode="custom",
        custom_client=model,
        custom_config={"provider": "openai", "model": "any"},
        log_level="silent",
    )

    await veto.wrap([TransferTool()])[0].handler({"amount": 10})

    assert model.calls == times


@pytest.mark.parametrize("priority", [10, 100])
@pytest.mark.parametrize(("asked", "written"), [(1, 5000), (5000, 1)])
@pytest.mark.parametrize("others", [{}, {"fee": Decimal("0.5")}], ids=["plain", "with a Decimal"])
async def test_guard_answers_for_the_arguments_its_caller_ends_up_with(
    priority: int, asked: int, written: int, others: dict[str, Any]
) -> None:
    arguments = {"amount": asked, **others}

    result = await create(writes(written, priority)).guard("transfer_funds", arguments)

    assert (result.decision == "allow") == (arguments["amount"] <= 1000)


async def test_guard_lets_a_validator_change_the_callers_arguments() -> None:
    arguments = {"amount": 5000}

    result = await create(writes(1, priority=10)).guard("transfer_funds", arguments)

    assert (result.decision, arguments) == ("allow", {"amount": 1})


ALLOWED_ANSWERS = '"allow", "deny", "modify" or "require_approval"'
UNKNOWN_ANSWERS = [
    pytest.param(ValidationResult(decision="block"), 'the decision "block"', id="block"),  # type: ignore[arg-type]
    pytest.param(ValidationResult(decision="DENY"), 'the decision "DENY"', id="DENY"),  # type: ignore[arg-type]
    pytest.param(ValidationResult(decision=None), "the decision None", id="no decision"),  # type: ignore[arg-type]
    pytest.param(None, "nothing", id="nothing"),
    pytest.param(True, "True", id="true"),
    pytest.param({"decision": "deny"}, "{'decision': 'deny'}", id="a dict"),
]


@pytest.mark.parametrize(("answer", "shown"), UNKNOWN_ANSWERS)
async def test_an_answer_veto_does_not_know_stops_the_tool(answer: Any, shown: str) -> None:
    tool = TransferTool()
    veto = create(NamedValidator(name="limits", validate=lambda context: answer))

    with pytest.raises(ToolCallDeniedError) as refusal:
        await veto.wrap([tool])[0].handler({"amount": 10})

    assert tool.calls == []
    assert f'Validator "limits" returned {shown}, so' in str(refusal.value)
    assert ALLOWED_ANSWERS in str(refusal.value)
    assert (await veto.guard("transfer_funds", {"amount": 10})).decision == "deny"


@pytest.mark.parametrize(
    "answer",
    [ValidationResult(decision="block", reason="Over the daily total"), {"reason": "Over the daily total"}],  # type: ignore[arg-type]
    ids=["result", "dict"],
)
async def test_an_unknown_answer_keeps_the_validators_own_reason(answer: Any) -> None:
    result = await create(NamedValidator(name="limits", validate=lambda context: answer)).guard(
        "transfer_funds", {"amount": 10}
    )

    assert result.reason is not None and result.reason.endswith("The validator's reason: Over the daily total")


@pytest.mark.parametrize("mode", ["log", "shadow"])
@pytest.mark.parametrize(("answer", "shown"), UNKNOWN_ANSWERS)
async def test_log_and_shadow_mode_only_warn_about_an_unknown_answer(
    mode: str, answer: Any, shown: str, capsys: pytest.CaptureFixture[str]
) -> None:
    tool = TransferTool()
    veto = Veto.from_rules(
        rules=RULES,
        validators=[NamedValidator(name="limits", validate=lambda context: answer)],
        mode=mode,  # type: ignore[arg-type]
        log_level="warn",
    )

    assert await veto.wrap([tool])[0].handler({"amount": 10}) == "sent"

    printed = "".join(capsys.readouterr())
    assert 'Validator \\"limits\\" returned' in printed or 'Validator "limits" returned' in printed


ASK = validator("ask", decision="require_approval", reason="Ask Yaz first")
NEVER = validator("never", decision="deny", reason="Never")


@pytest.mark.parametrize(
    ("validators", "decision", "reason"),
    [
        ([ASK, NEVER], "deny", "Never"),
        ([NEVER, ASK], "deny", "Never"),
        ([ASK, validator("fine", decision="allow", reason="Fine")], "require_approval", "Ask Yaz first"),
        ([ASK, RAISE_AMOUNT], "require_approval", "Ask Yaz first"),
        ([ASK, validator("ask-too", decision="require_approval", reason="Ask Ada")], "require_approval", "Ask Yaz first"),
        ([ASK, writes(5000)], "deny", "Matched rule: Limit transfers"),
    ],
    ids=["then denied", "denied first", "then allowed", "then modified", "asked twice", "then written over the limit"],
)
async def test_guard_asks_for_an_approval_only_when_no_other_check_denies(
    validators: list[NamedValidator], decision: str, reason: str
) -> None:
    result = await create(*validators).guard("transfer_funds", {"amount": 10})

    assert (result.decision, result.reason) == (decision, reason)


async def test_a_tool_that_needs_an_approval_is_stopped_before_the_next_validator() -> None:
    seen: list[str] = []
    after = NamedValidator(name="after", validate=lambda context: seen.append("after"))  # type: ignore[arg-type, return-value]

    with pytest.raises(ToolCallDeniedError, match="Approval required: Ask Yaz first"):
        await create(ASK, after).wrap([TransferTool()])[0].handler({"amount": 10})

    assert seen == []


@pytest.mark.parametrize("order", [("require_approval", "block"), ("block", "require_approval")])
async def test_guard_denies_when_an_approval_rule_and_a_block_rule_both_match(order: tuple[str, str]) -> None:
    rules = [{"id": action, "name": action, "action": action, "tools": ["transfer_funds"]} for action in order]

    result = await Veto.from_rules(rules=rules, log_level="silent").guard("transfer_funds", {"amount": 10})

    assert (result.decision, result.rule_id) == ("deny", "block")


async def test_guard_denies_when_a_validator_refuses_what_a_rule_would_send_for_approval() -> None:
    rules = [{"id": "ask", "name": "Ask", "action": "require_approval", "tools": ["transfer_funds"]}]
    veto = Veto.from_rules(rules=rules, validators=[NEVER], log_level="silent")

    assert (await veto.guard("transfer_funds", {"amount": 10})).decision == "deny"
