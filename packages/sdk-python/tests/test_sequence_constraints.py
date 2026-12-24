import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

import pytest
from pydantic import HttpUrl

from veto import FeedSnapshot, InMemoryFeedProvider, Veto
from veto.rules import (
    evaluate_agent_scope,
    evaluate_condition_collections,
    evaluate_sequence_constraints,
    rule_applies_to_agent,
)
from veto.types.config import NamedValidator, ToolCallHistoryEntry, ValidationContext, ValidationResult
from veto.types.tool import ToolCall


def _entry(
    tool_name: str,
    arguments: dict,
    timestamp: datetime,
    decision: Literal["allow", "deny", "modify", "require_approval"] = "allow",
) -> ToolCallHistoryEntry:
    return ToolCallHistoryEntry(
        tool_name=tool_name,
        arguments=arguments,
        validation_result=ValidationResult(decision=decision),
        timestamp=timestamp,
    )


def test_agents_include_scope_matches_current_agent() -> None:
    rule = {"agents": ["agent-a", "agent-b"]}

    assert rule_applies_to_agent(rule, "agent-a")
    assert not rule_applies_to_agent(rule, "agent-c")
    assert not rule_applies_to_agent(rule, None)


def test_agents_exclusion_scope_skips_excluded_agent() -> None:
    rule = {"agents": {"not": ["agent-internal"]}}

    assert not evaluate_agent_scope(rule["agents"], "agent-internal")
    assert evaluate_agent_scope(rule["agents"], "agent-external")
    assert evaluate_agent_scope(rule["agents"], None)


def test_rule_without_agents_scope_applies_to_everyone() -> None:
    rule = {"action": "block"}

    assert rule_applies_to_agent(rule, "agent-a")
    assert rule_applies_to_agent(rule, "agent-b")
    assert rule_applies_to_agent(rule, None)


def test_agents_scope_combines_with_existing_conditions() -> None:
    rule = {
        "agents": ["ops-agent"],
        "conditions": [
            {
                "field": "arguments.amount",
                "operator": "greater_than",
                "value": 1000,
            }
        ],
    }

    scoped_high_value = rule_applies_to_agent(
        rule, "ops-agent"
    ) and evaluate_condition_collections(
        rule.get("conditions"),
        rule.get("condition_groups"),
        {"arguments": {"amount": 5000}},
    )
    scoped_low_value = rule_applies_to_agent(
        rule, "ops-agent"
    ) and evaluate_condition_collections(
        rule.get("conditions"),
        rule.get("condition_groups"),
        {"arguments": {"amount": 100}},
    )
    other_agent_high_value = rule_applies_to_agent(
        rule, "support-agent"
    ) and evaluate_condition_collections(
        rule.get("conditions"),
        rule.get("condition_groups"),
        {"arguments": {"amount": 5000}},
    )

    assert scoped_high_value
    assert not scoped_low_value
    assert not other_agent_high_value


def test_blocked_by_without_conditions() -> None:
    now = datetime.now(timezone.utc)
    rule = {
        "blocked_by": [
            {"tool": "read_file"},
        ],
    }

    assert evaluate_sequence_constraints(rule, [_entry("read_file", {}, now)], now=now)
    assert not evaluate_sequence_constraints(rule, [], now=now)


def test_blocked_by_with_conditions() -> None:
    now = datetime.now(timezone.utc)
    rule = {
        "blocked_by": [
            {
                "tool": "read_file",
                "conditions": [
                    {
                        "field": "arguments.path",
                        "operator": "starts_with",
                        "value": "/etc/secrets",
                    }
                ],
            }
        ],
    }

    public_read = _entry("read_file", {"path": "/tmp/public.txt"}, now)
    secret_read = _entry("read_file", {"path": "/etc/secrets/token"}, now)

    assert not evaluate_sequence_constraints(rule, [public_read], now=now)
    assert evaluate_sequence_constraints(rule, [secret_read], now=now)


def test_requires_without_time_window() -> None:
    now = datetime.now(timezone.utc)
    rule = {
        "requires": [
            {"tool": "verify_identity"},
        ],
    }

    assert evaluate_sequence_constraints(rule, [], now=now)
    assert not evaluate_sequence_constraints(
        rule,
        [_entry("verify_identity", {"user_id": "u-1"}, now)],
        now=now,
    )


def test_requires_within_window() -> None:
    now = datetime.now(timezone.utc)
    rule = {
        "requires": [
            {"tool": "verify_identity", "within": 300},
        ],
    }

    recent = _entry(
        "verify_identity",
        {"user_id": "u-2"},
        now - timedelta(seconds=299),
    )
    expired = _entry(
        "verify_identity",
        {"user_id": "u-2"},
        now - timedelta(seconds=301),
    )

    assert not evaluate_sequence_constraints(rule, [recent], now=now)
    assert evaluate_sequence_constraints(rule, [expired], now=now)


def test_multiple_sequence_constraints_on_one_rule() -> None:
    now = datetime.now(timezone.utc)
    rule = {
        "blocked_by": [{"tool": "read_file"}],
        "requires": [{"tool": "verify_identity"}],
    }

    history_with_verify_only = [_entry("verify_identity", {"user_id": "u-3"}, now)]
    history_with_verify_and_read = [
        _entry("verify_identity", {"user_id": "u-3"}, now),
        _entry("read_file", {"path": "/tmp/a.txt"}, now),
    ]

    assert not evaluate_sequence_constraints(rule, history_with_verify_only, now=now)
    assert evaluate_sequence_constraints(rule, history_with_verify_and_read, now=now)
    assert evaluate_sequence_constraints(rule, [], now=now)


def test_interaction_with_condition_based_rules() -> None:
    now = datetime.now(timezone.utc)
    rule = {
        "conditions": [
            {
                "field": "arguments.amount",
                "operator": "greater_than",
                "value": 1000,
            }
        ],
        "requires": [{"tool": "verify_identity"}],
    }

    high_value_context = {"arguments": {"amount": 5000}}
    low_value_context = {"arguments": {"amount": 100}}
    history = []

    high_value_match = evaluate_condition_collections(
        rule.get("conditions"),
        rule.get("condition_groups"),
        high_value_context,
    ) and evaluate_sequence_constraints(rule, history, now=now)
    low_value_match = evaluate_condition_collections(
        rule.get("conditions"),
        rule.get("condition_groups"),
        low_value_context,
    ) and evaluate_sequence_constraints(rule, history, now=now)

    assert high_value_match
    assert not low_value_match


def test_history_size_limit_effect() -> None:
    now = datetime.now(timezone.utc)
    rule = {"requires": [{"tool": "bootstrap"}]}

    full_history = [_entry("bootstrap", {"ok": True}, now - timedelta(seconds=1))]
    for i in range(100):
        full_history.append(_entry("noop", {"i": i}, now))

    retained_history = full_history[-100:]

    assert not evaluate_sequence_constraints(rule, full_history, now=now)
    assert evaluate_sequence_constraints(rule, retained_history, now=now)


def _block(tool: str, **constraints: Any) -> dict[str, Any]:
    return {"id": f"stop-{tool}", "name": f"Stop {tool}", "action": "block", "tools": [tool], **constraints}


def _create(*rules: dict[str, Any], **options: Any) -> Veto:
    return Veto.from_rules(rules=list(rules), log_level="silent", **options)


async def _decide(veto: Veto, tool: str, **arguments: Any) -> str:
    return (await veto.guard(tool, arguments)).decision


AFTER_SECRETS = _block(
    "send_email",
    blocked_by=[
        {
            "tool": "read_file",
            "conditions": [{"field": "arguments.path", "operator": "starts_with", "value": "/etc/secrets"}],
        }
    ],
)
AFTER_LOGIN = _block("transfer", requires=[{"tool": "login"}])


async def test_blocked_by_holds_for_longer_than_the_call_history() -> None:
    veto = _create(AFTER_SECRETS)

    await veto.guard("read_file", {"path": "/tmp/public"})
    assert await _decide(veto, "send_email") == "allow"
    await veto.guard("read_file", {"path": "/etc/secrets/token"})
    for _ in range(150):
        await veto.guard("noop", {})
    await veto.guard("read_file", {"path": "/tmp/public"})

    assert await _decide(veto, "send_email") == "deny"


async def test_requires_looks_only_at_the_calls_the_history_still_has() -> None:
    veto = _create(AFTER_LOGIN)

    assert await _decide(veto, "transfer") == "deny"
    await veto.guard("login", {})
    for _ in range(99):
        await veto.guard("noop", {})

    assert await _decide(veto, "transfer") == "allow"
    assert await _decide(veto, "transfer") == "deny"


async def test_clear_history_forgets_which_calls_met_a_constraint() -> None:
    veto = _create(AFTER_LOGIN, AFTER_SECRETS)
    await veto.guard("login", {})
    await veto.guard("read_file", {"path": "/etc/secrets/token"})

    veto.clear_history()

    assert await _decide(veto, "transfer") == "deny"
    assert await _decide(veto, "send_email") == "allow"


@pytest.mark.parametrize(("age", "in_time"), [(299, True), (301, False)])
def test_within_applies_to_calls_the_history_no_longer_has(age: int, in_time: bool) -> None:
    from veto.core.sequence_memory import SequenceMemory

    now = datetime.now()
    rule = {"blocked_by": [{"tool": "login", "within": 300}]}
    memory = SequenceMemory()
    memory.record(_entry("login", {}, now - timedelta(seconds=age)), [rule])

    assert evaluate_sequence_constraints(rule, [], now, last_met=memory.last_met) == in_time


def test_a_constraint_keeps_its_memory_when_the_rules_are_read_again() -> None:
    from veto.core.sequence_memory import SequenceMemory

    now = datetime.now()
    memory = SequenceMemory()
    memory.record(_entry("read_file", {"path": "/etc/secrets/token"}, now), [AFTER_SECRETS])
    read_again = json.loads(json.dumps(AFTER_SECRETS, sort_keys=True))
    other = _block("send_email", blocked_by=[{"tool": "read_file"}])

    assert evaluate_sequence_constraints(read_again, [], now, last_met=memory.last_met)
    assert not evaluate_sequence_constraints(other, [], now, last_met=memory.last_met)


def test_a_constraint_remembers_the_latest_call_besides_the_one_that_is_checked_again() -> None:
    from veto.core.sequence_memory import SequenceMemory

    now = datetime.now()
    constraint = {"tool": "pay"}
    memory = SequenceMemory()
    for second, call_id in enumerate(["first", "second", "third", "first", "first"]):
        entry = replace(_entry("pay", {}, now + timedelta(seconds=second)), wrapped_call_id=call_id)
        memory.record(entry, [{"blocked_by": [constraint]}])

    assert memory.last_met(constraint) == now + timedelta(seconds=4)
    assert memory.last_met(constraint, "third") == now + timedelta(seconds=4)
    assert memory.last_met(constraint, "first") == now + timedelta(seconds=2)


async def _check(veto: Veto, wrapped_call_id: Optional[str], tool: str, **arguments: Any) -> bool:
    # Some providers give every call the same ID.
    call = ToolCall(id="call-1", name=tool, arguments=arguments)
    return (await veto.validate_tool_call(call, wrapped_call_id=wrapped_call_id)).allowed


LARGE = {"field": "arguments.amount", "operator": "greater_than", "value": 1000}


async def test_a_call_that_is_checked_twice_counts_once() -> None:
    veto = _create(_block("pay", blocked_by=[{"tool": "pay", "within": 60}]))

    assert await _check(veto, "first", "pay", amount=1)
    assert await _check(veto, "first", "pay", amount=2)

    assert not await _check(veto, "second", "pay", amount=1)
    assert not await _check(veto, None, "pay", amount=1)


@pytest.mark.parametrize("calls_in_between", [0, 150])
async def test_an_older_call_still_counts_when_a_call_is_checked_again(calls_in_between: int) -> None:
    veto = _create(_block("pay", conditions=[LARGE], blocked_by=[{"tool": "pay"}]))
    assert await _check(veto, "older", "pay", amount=1)
    for _ in range(calls_in_between):
        await veto.guard("noop", {})

    assert await _check(veto, "edited", "pay", amount=1)
    assert not await _check(veto, "edited", "pay", amount=5000)


async def test_a_call_does_not_satisfy_its_own_requirement() -> None:
    veto = _create(_block("pay", conditions=[LARGE], requires=[{"tool": "pay"}]))

    assert await _check(veto, "edited", "pay", amount=1)
    assert not await _check(veto, "edited", "pay", amount=5000)


@pytest.mark.parametrize(
    ("tool", "user", "allowed", "satisfies"),
    [
        ("verify", "ada", True, True),
        ("verify", "bob", True, False),
        ("verify", "eve", False, False),
        ("look_up", "ada", True, False),
    ],
    ids=["the same user", "another user", "refused", "another tool"],
)
async def test_only_the_last_check_of_a_call_satisfies_a_requirement(
    tool: str, user: str, allowed: bool, satisfies: bool
) -> None:
    ada, eve = ({"field": "arguments.user", "operator": "equals", "value": name} for name in ("ada", "eve"))
    veto = _create(
        _block("verify", conditions=[eve]), _block("pay", requires=[{"tool": "verify", "conditions": [ada]}])
    )

    assert await _check(veto, "edited", "verify", user="ada")
    assert await _check(veto, "edited", tool, user=user) == allowed

    assert await _check(veto, "payment", "pay") == satisfies


@pytest.mark.parametrize("path", ["/tmp/public", "/root/key"])
async def test_every_check_of_a_call_blocks_later_calls(path: str) -> None:
    root = {"field": "arguments.path", "operator": "starts_with", "value": "/root"}
    veto = _create(AFTER_SECRETS, _block("read_file", conditions=[root]))

    assert await _check(veto, "edited", "read_file", path="/etc/secrets/token")
    assert await _check(veto, "edited", "read_file", path=path) == (path == "/tmp/public")

    assert await _decide(veto, "send_email") == "deny"


@pytest.mark.parametrize("name", ["verify", "identity"])
async def test_a_requirement_finds_a_tool_under_its_name_and_its_key(name: str) -> None:
    def verify(user: str) -> str:
        return "verified"

    veto = _create(_block("pay", requires=[{"tool": name}]))
    veto.wrap({"identity": verify})

    assert await _check(veto, "first", "identity", user="ada")

    assert await _check(veto, "payment", "pay")


async def test_validators_see_the_other_calls_and_the_history_shows_every_check() -> None:
    seen: list[list[int]] = []

    def note(context: ValidationContext) -> ValidationResult:
        seen.append([entry.arguments["amount"] for entry in context.call_history])
        return ValidationResult(decision="allow")

    veto = _create(validators=[NamedValidator(name="note", validate=note)])
    for wrapped_call_id, amount in (("first", 1), ("second", 2), ("second", 3), (None, 4), (None, 5)):
        await _check(veto, wrapped_call_id, "pay", amount=amount)

    assert seen == [[], [1], [1], [1, 2, 3], [1, 2, 3, 4]]
    assert [entry["arguments"]["amount"] for entry in json.loads(veto.export_decisions("json"))] == [1, 2, 3, 4, 5]


async def test_a_call_that_waits_for_an_approval_blocks_later_calls_but_satisfies_nothing() -> None:
    ask = {"id": "ask", "name": "Ask", "action": "require_approval", "tools": ["login", "read_file"]}
    veto = _create(ask, AFTER_LOGIN, AFTER_SECRETS)

    assert await _decide(veto, "login") == "require_approval"
    assert await _decide(veto, "read_file", path="/etc/secrets/token") == "require_approval"

    assert await _decide(veto, "transfer") == "deny"
    assert await _decide(veto, "send_email") == "deny"


async def test_an_approved_call_satisfies_requires_once_the_app_says_the_tool_ran() -> None:
    ask = {"id": "ask", "name": "Ask", "action": "require_approval", "tools": ["login"]}
    veto = _create(ask, AFTER_LOGIN)
    await veto.guard("login", {"user": "ada"})

    veto.log_tool_execution("login", {"user": "ada"}, {"ok": True})

    assert await _decide(veto, "transfer") == "allow"


def test_log_tool_execution_records_whether_the_tool_failed() -> None:
    veto = _create()

    veto.log_tool_execution("login", {"user": "ada"}, "welcome", tool_call_id="call-1")
    veto.log_tool_execution("login", {"user": "ada"}, error=RuntimeError("wrong password"))

    recorded = json.loads(veto.export_decisions("json"))
    assert [(entry["decision"], entry["reason"]) for entry in recorded] == [
        ("allow", "Tool execution completed"),
        ("allow", "Tool execution failed"),
    ]


def _visited(fallback: str) -> dict[str, Any]:
    bad_sites = {"kind": "feed", "feed_id": "bad", "version": "1", "max_staleness_sec": 60, "fallback": fallback}
    return {"tool": "browse", "conditions": [{"field": "arguments.url", "operator": "in", "value": bad_sites}]}


@pytest.mark.parametrize("fallback", ["fail_open", "fail_closed"])
@pytest.mark.parametrize(("url", "listed"), [("bad.example", True), ("good.example", False)])
async def test_conditions_on_earlier_calls_read_the_feed(fallback: str, url: str, listed: bool) -> None:
    feed = InMemoryFeedProvider()
    feed.put("bad", FeedSnapshot(data=["bad.example"], refreshed_at_ms=time.time() * 1000))
    veto = _create(
        _block("send", blocked_by=[_visited(fallback)]),
        _block("report", requires=[_visited(fallback)]),
        feed_provider=feed,
    )

    await veto.guard("browse", {"url": url})

    assert await _decide(veto, "send") == ("deny" if listed else "allow")
    assert await _decide(veto, "report") == ("allow" if listed else "deny")


@pytest.mark.parametrize(("fallback", "after_visit"), [("fail_open", "allow"), ("fail_closed", "deny")])
async def test_a_feed_that_cannot_be_read_satisfies_no_requirement(fallback: str, after_visit: str) -> None:
    veto = _create(
        _block("send", blocked_by=[_visited(fallback)]),
        _block("report", requires=[_visited(fallback)]),
        feed_provider=InMemoryFeedProvider(),
    )

    await veto.guard("browse", {"url": "any.example"})

    assert await _decide(veto, "send") == after_visit
    assert await _decide(veto, "report") == "deny"


def test_within_counts_real_time_when_the_clocks_go_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    try:
        before = datetime(2026, 10, 25, 2, 59)
        two_minutes_later = datetime(2026, 10, 25, 2, 1, fold=1)
        rule = {"blocked_by": [{"tool": "read_file", "within": 300}]}

        assert evaluate_sequence_constraints(rule, [_entry("read_file", {}, before)], now=two_minutes_later)
    finally:
        monkeypatch.undo()
        time.tzset()


async def test_an_earlier_url_matches_with_or_without_the_slash_at_the_end() -> None:
    def block(operator: str, value: Any, tool: str) -> dict[str, Any]:
        condition = {"field": "arguments.url", "operator": operator, "value": value}
        return {
            "id": tool,
            "name": tool,
            "action": "block",
            "tools": [tool],
            "blocked_by": [{"tool": "open_page", "conditions": [condition]}],
        }

    for url in ("https://bank.example", "https://bank.example/"):
        rules = [block("equals", url, "send_email"), block("not_in", [url], "send_message")]
        veto = Veto.from_rules(rules=rules, log_level="silent")

        await veto.guard("open_page", {"url": HttpUrl("https://bank.example")})

        assert (url, (await veto.guard("send_email", {})).decision) == (url, "deny")
        assert (url, (await veto.guard("send_message", {})).decision) == (url, "allow")
