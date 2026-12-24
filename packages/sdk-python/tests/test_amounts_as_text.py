"""Amounts sent as text, arguments that are missing, and lists of recipients in one string."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from veto import Veto, VetoOptions
from veto.deterministic.types import ArgumentConstraint
from veto.deterministic.validator import validate_deterministic
from veto.rules.local_evaluator import evaluate_rules_locally
from veto.types.config import ValidationResult

LIMIT = {"field": "arguments.amount", "operator": "greater_than", "value": 1000}
RULE: dict[str, Any] = {
    "id": "large-transfers",
    "name": "Block transfers over $1,000",
    "enabled": True,
    "severity": "high",
    "action": "block",
    "tools": ["transfer"],
    "conditions": [LIMIT],
}

OVER_THE_LIMIT = [12000, Decimal("12000"), "12000", " 12000.50 ", "+12000", "1.2e4", "1000.01"]
UNREADABLE = [
    "12,000", "$12000", "12_000", "12k", "0x2EE0", "१२०००", "Infinity", "all",
    True, float("nan"), float("inf"), [12000], {"value": 12000},
]
WITHIN_THE_LIMIT = [10, 1000, "10", "1000", "1e2", "-5", "", "  ", None]


@pytest.fixture
def create(tmp_path: Path) -> Any:
    async def create_veto(*rules: dict[str, Any], mode: str = "strict") -> Veto:
        (tmp_path / "rules").mkdir(exist_ok=True)
        (tmp_path / "veto.config.yaml").write_text(
            f'version: "1.0"\nmode: {mode}\nvalidation:\n  mode: local\n'
        )
        (tmp_path / "rules" / "rules.yaml").write_text(
            json.dumps({"version": "1.0", "rules": list(rules) or [RULE]})
        )
        return await Veto.init(VetoOptions(config_dir=str(tmp_path), log_level="silent"))

    return create_veto


def with_condition(operator: str, value: Any, action: str = "block") -> dict[str, Any]:
    return {
        **RULE,
        "action": action,
        "conditions": [{"field": "arguments.amount", "operator": operator, "value": value}],
    }


class Tool:
    def __init__(self, name: str) -> None:
        self.name = name
        self.description = name
        self.calls: list[Any] = []

    async def handler(self, arguments: dict[str, Any]) -> str:
        self.calls.append(arguments)
        return "done"


async def test_stops_an_amount_over_the_limit_as_a_number_or_text(create: Any) -> None:
    veto = await create()
    for amount in OVER_THE_LIMIT:
        result = await veto.guard("transfer", {"amount": amount})
        assert (amount, result.decision, result.reason) == (
            amount,
            "deny",
            "Matched rule: Block transfers over $1,000",
        )


async def test_stops_an_amount_it_cannot_read_and_says_so(create: Any) -> None:
    veto = await create()
    for amount in UNREADABLE:
        result = await veto.guard("transfer", {"amount": amount})
        assert result.decision == "deny", amount
        assert "arguments.amount is" in result.reason, amount

    assert (await veto.guard("transfer", {"amount": "12,000"})).reason == (
        "Matched rule: Block transfers over $1,000 "
        '(arguments.amount is "12,000", which Veto can\'t read as a number)'
    )
    assert (await veto.guard("transfer", {"amount": [12000]})).reason == (
        "Matched rule: Block transfers over $1,000 (arguments.amount isn't a number)"
    )


async def test_allows_an_amount_within_the_limit_and_a_call_without_one(create: Any) -> None:
    veto = await create()
    for amount in WITHIN_THE_LIMIT:
        assert (await veto.guard("transfer", {"amount": amount})).decision == "allow", amount
    assert (await veto.guard("transfer", {})).decision == "allow"


async def test_does_not_run_a_wrapped_tool_with_an_amount_over_the_limit_in_text(create: Any) -> None:
    transfer = Tool("transfer")
    [wrapped] = (await create()).wrap([transfer])
    for amount in ("12000", "12,000"):
        with pytest.raises(Exception, match="Block transfers over"):
            await wrapped.handler({"amount": amount})
    await wrapped.handler({"amount": "10"})
    assert transfer.calls == [{"amount": "10"}]


@pytest.mark.parametrize(
    ("operator", "limit", "stopped", "allowed"),
    [
        ("greater_than_or_equal", 1000, "1000", "999"),
        ("less_than", 10, "5", "10"),
        ("less_than_or_equal", 10, "10", "11"),
    ],
)
async def test_reads_text_for_every_comparison(
    create: Any, operator: str, limit: int, stopped: str, allowed: str
) -> None:
    veto = await create(with_condition(operator, limit))
    assert (await veto.guard("transfer", {"amount": stopped})).decision == "deny"
    assert (await veto.guard("transfer", {"amount": "twelve"})).decision == "deny"
    assert (await veto.guard("transfer", {"amount": allowed})).decision == "allow"


async def test_asks_for_approval_when_the_amount_is_text(create: Any) -> None:
    veto = await create(with_condition("greater_than", 1000, "require_approval"))
    assert (await veto.guard("transfer", {"amount": "12000"})).decision == "require_approval"
    assert (await veto.guard("transfer", {"amount": "12,000"})).decision == "require_approval"
    assert (await veto.guard("transfer", {"amount": "10"})).decision == "allow"


async def test_compares_text_with_a_share_of_another_number(create: Any) -> None:
    share = {**LIMIT, "operator": "percent_of", "value": 10, "reference": "arguments.balance"}
    veto = await create({**RULE, "conditions": [share]})
    for amount, balance, decision in (
        ("200", 1000, "deny"),
        ("200", "1000", "deny"),
        ("2,000", 1000, "deny"),
        ("50", 1000, "allow"),
    ):
        arguments = {"amount": amount, "balance": balance}
        assert (await veto.guard("transfer", arguments)).decision == decision, arguments


SHARE = {**LIMIT, "operator": "percent_of", "value": 10, "reference": "arguments.balance"}


@pytest.mark.parametrize(
    ("amount", "balance", "decision"),
    [
        (5000, -500, "deny"),
        ("5000", "-500", "deny"),
        (Decimal(5000), Decimal(-500), "deny"),
        (-49, -500, "deny"),
        (-50, -500, "allow"),
        (-5000, -500, "allow"),
    ],
)
async def test_compares_with_a_share_of_a_negative_number(
    create: Any, amount: Any, balance: Any, decision: str
) -> None:
    veto = await create({**RULE, "conditions": [SHARE]})
    assert (await veto.guard("transfer", {"amount": amount, "balance": balance})).decision == decision


@pytest.mark.parametrize("percent", [7, 14, 28, 55, 56, 110])
async def test_an_amount_of_exactly_the_share_is_not_over_it(create: Any, percent: int) -> None:
    veto = await create({**RULE, "conditions": [{**SHARE, "value": percent}]})
    for amount, decision in ((percent, "allow"), (percent + 0.01, "deny")):
        assert (await veto.guard("transfer", {"amount": amount, "balance": 100})).decision == decision


@pytest.mark.parametrize(
    ("arguments", "decision"),
    [
        ({"amount": 9000, "balance": "10,000"}, "deny"),
        ({"amount": 9000, "balance": [10000]}, "deny"),
        ({"amount": 9000, "balance": True}, "deny"),
        ({"amount": "9,000", "balance": "10,000"}, "deny"),
        ({"amount": 9000, "balance": 0}, "allow"),
        ({"amount": 9000, "balance": "0"}, "allow"),
        ({"amount": "9,000", "balance": 0}, "allow"),
        ({"amount": 9000}, "allow"),
        ({"amount": 9000, "balance": None}, "allow"),
        ({"amount": 9000, "balance": "  "}, "allow"),
        ({"balance": "10,000"}, "allow"),
    ],
)
async def test_a_share_of_a_number_it_cannot_read_counts_as_past_the_limit(
    create: Any, arguments: dict[str, Any], decision: str
) -> None:
    veto = await create({**RULE, "conditions": [SHARE]})
    assert (await veto.guard("transfer", arguments)).decision == decision


async def test_says_which_number_of_a_share_it_cannot_read(create: Any) -> None:
    veto = await create({**RULE, "conditions": [SHARE]})
    assert (await veto.guard("transfer", {"amount": 9000, "balance": "10,000"})).reason == (
        "Matched rule: Block transfers over $1,000 "
        '(arguments.balance is "10,000", which Veto can\'t read as a number)'
    )
    assert (await veto.guard("transfer", {"amount": 9000, "balance": [10000]})).reason == (
        "Matched rule: Block transfers over $1,000 (arguments.balance isn't a number)"
    )


@pytest.mark.parametrize("action", ["require_approval", "allow"])
async def test_an_unreadable_share_matches_every_rule_except_one_that_allows(create: Any, action: str) -> None:
    veto = await create({**RULE, "action": action, "conditions": [SHARE]})
    result = await veto.guard("transfer", {"amount": 9000, "balance": "10,000"})
    assert (result.decision, result.rule_id) == (
        ("require_approval", "large-transfers") if action == "require_approval" else ("allow", None)
    )


async def test_leaves_the_call_alone_when_another_condition_rules_it_out(create: Any) -> None:
    in_dollars = {"field": "arguments.currency", "operator": "equals", "value": "USD"}
    veto = await create({**RULE, "conditions": [LIMIT, in_dollars]})
    for currency, decision in (("EUR", "allow"), ("USD", "deny")):
        result = await veto.guard("transfer", {"amount": "12,000", "currency": currency})
        assert result.decision == decision


@pytest.mark.parametrize("mode", ["log", "shadow"])
async def test_keeps_running_in_the_modes_that_only_record(create: Any, mode: str) -> None:
    transfer = Tool("transfer")
    [wrapped] = (await create(mode=mode)).wrap([transfer])
    assert await wrapped.handler({"amount": "12,000"}) == "done"


@pytest.mark.parametrize(("amount", "runs"), [("12000", False), ("12,000", False), ("10", True)])
async def test_counts_an_earlier_amount_in_text(create: Any, amount: str, runs: bool) -> None:
    after_deposit = {
        **RULE,
        "tools": ["withdraw"],
        "conditions": None,
        "blocked_by": [{"tool": "deposit", "conditions": [LIMIT]}],
    }
    del after_deposit["conditions"]
    veto = await create(after_deposit)
    withdraw = Tool("withdraw")
    [checked_deposit, checked_withdraw] = veto.wrap([Tool("deposit"), withdraw])
    await checked_deposit.handler({"amount": amount})
    try:
        await checked_withdraw.handler({})
    except Exception:
        pass
    assert bool(withdraw.calls) is runs


def test_gives_the_same_answers_without_a_veto_instance() -> None:
    for amounts, decision in (
        ([*OVER_THE_LIMIT, *UNREADABLE], "deny"),
        (WITHIN_THE_LIMIT, None),
    ):
        for amount in amounts:
            result = evaluate_rules_locally([RULE], "transfer", {"arguments": {"amount": amount}})
            assert result.decision == decision, amount

    allow = with_condition("less_than", 100, "allow")
    for amount, decision in (("50", "allow"), ("all", None)):
        result = evaluate_rules_locally([allow], "transfer", {"arguments": {"amount": amount}})
        assert result.decision == decision


def test_checks_number_limits_from_the_server_against_text() -> None:
    limit = ArgumentConstraint(argument_name="amount", enabled=True, maximum=1000)
    for amount, decision in (("12000", "deny"), ("12,000", "deny"), ("10", "allow"), ("", "allow")):
        assert validate_deterministic("transfer", {"amount": amount}, [limit]).decision == decision


BUDGET = {
    "budgets": [{"scope": "session", "limit": 50, "currency": "USD", "window": "session"}],
    "cost_extraction": {"default": "arguments.cost", "overrides": {"search": "arguments.price"}},
}


def with_budget(mode: str = "strict", validator: Any = None) -> Veto:
    return Veto.from_rules(
        rules=[],
        economic_policy=BUDGET,
        validators=[validator] if validator else None,
        mode=mode,  # type: ignore[arg-type]
        log_level="silent",
    )


def get_spent(veto: Veto) -> float:
    status = veto.get_economic_budget_status()
    assert status is not None
    return status.spent


@pytest.mark.parametrize("cost", [60, "60", " 60.0 ", "6e1", Decimal("60")])
async def test_a_budget_stops_an_amount_over_it_as_a_number_or_text(cost: Any) -> None:
    veto = with_budget()
    result = await veto.guard("pay", {"cost": cost})
    assert (result.decision, result.reason) == ("deny", "Economic: budget_exceeded")
    assert get_spent(veto) == 0


@pytest.mark.parametrize("cost", [10, "10", " 10.0 ", "1e1", Decimal("10")])
async def test_a_budget_counts_an_amount_within_it_as_a_number_or_text(cost: Any) -> None:
    veto = with_budget()
    assert (await veto.guard("pay", {"cost": cost})).decision == "allow"
    assert get_spent(veto) == 10


async def test_a_budget_stops_an_amount_it_cannot_read_and_says_so() -> None:
    veto = with_budget()
    for cost in UNREADABLE:
        result = await veto.guard("pay", {"cost": cost})
        assert result.decision == "deny", cost
        assert result.reason is not None and result.reason.startswith("arguments.cost is"), cost
        assert result.economic_denial is not None and result.economic_denial.reason == "invalid_cost"
    assert get_spent(veto) == 0

    assert (await veto.guard("search", {"price": "6,000"})).reason == (
        'arguments.price is "6,000", which Veto can\'t read as a number, so the budget can\'t count it. '
        "Send a number without separators or symbols, such as 6000."
    )


async def test_a_budget_leaves_a_call_without_an_amount_alone() -> None:
    veto = with_budget()
    for arguments in ({}, {"cost": None}, {"cost": ""}, {"cost": "  "}):
        assert (await veto.guard("pay", arguments)).decision == "allow", arguments
    assert get_spent(veto) == 0


@pytest.mark.parametrize("mode", ["log", "shadow"])
async def test_a_budget_only_records_an_unreadable_amount_in_the_modes_that_never_stop_a_tool(mode: str) -> None:
    veto = with_budget(mode)
    result = await veto.guard("pay", {"cost": "6,000"})
    assert result.decision == "allow"
    assert result.shadow_decision == ("deny" if mode == "shadow" else None)
    recorded = veto.export_decisions("json")
    assert 'arguments.cost is \\"6,000\\"' in recorded
    assert ("[LOG MODE] Would block" in recorded) == (mode == "log")

    def refuse(context: Any) -> ValidationResult:
        return ValidationResult(decision="deny", reason="not today")

    refused = await with_budget(mode, refuse).guard("pay", {"cost": "6,000"})
    assert (refused.decision, refused.reason) == ("deny", "not today")


@pytest.mark.parametrize(("written", "decision", "spent"), [(60, "deny", 0), ("6,000", "deny", 0), (20, "allow", 20)])
async def test_a_budget_counts_the_amount_a_validator_wrote_into_the_arguments(
    written: Any, decision: str, spent: float
) -> None:
    def write(context: Any) -> ValidationResult:
        context.arguments["cost"] = written
        return ValidationResult(decision="allow")

    veto = with_budget(validator=write)
    assert (await veto.guard("pay", {"cost": 1})).decision == decision
    assert get_spent(veto) == spent


@pytest.mark.parametrize(("operator", "value"), [("not_in", ["US", "CA"]), ("not_equals", "US")])
async def test_stops_a_call_that_leaves_out_what_the_rule_requires(
    create: Any, operator: str, value: Any
) -> None:
    country = {"field": "arguments.country", "operator": operator, "value": value}
    veto = await create({**RULE, "conditions": [country]})
    assert (await veto.guard("transfer", {})).decision == "deny"
    assert (await veto.guard("transfer", {"country": "DE"})).decision == "deny"
    assert (await veto.guard("transfer", {"country": "us"})).decision == "allow"


@pytest.mark.parametrize(
    ("recipients", "decision"),
    [
        ("someone@example.com", "allow"),
        (", ".join(f"person{n}@example.com" for n in range(5)), "allow"),
        (";".join(f"person{n}@example.com" for n in range(6)), "deny"),
        ([f"person{n}@example.com" for n in range(6)], "deny"),
        ("", "allow"),
    ],
)
async def test_counts_recipients_in_one_string(create: Any, recipients: Any, decision: str) -> None:
    many = {"field": "arguments.to", "operator": "length_greater_than", "value": 5}
    veto = await create({**RULE, "conditions": [many]})
    assert (await veto.guard("transfer", {"to": recipients})).decision == decision
