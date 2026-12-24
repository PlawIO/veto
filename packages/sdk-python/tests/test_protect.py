"""Tests for top-level protect() API."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from veto import ToolCallDeniedError, Veto, protect
from veto.types.config import NamedValidator, ValidationContext, ValidationResult

protect_module = importlib.import_module("veto.core.protect")


class MockTool:
    def __init__(self, name: str, response: str = "ok"):
        self.name = name
        self.response = response
        self.calls = 0

    async def handler(self, args: dict[str, object]) -> str:
        _ = args
        self.calls += 1
        return self.response


class FakeVeto:
    def wrap(self, tools: list[MockTool]) -> list[MockTool]:
        return tools

    def wrap_tool(self, tool: MockTool) -> MockTool:
        return tool


@pytest.fixture(autouse=True)
def _reset_protect_cache() -> None:
    protect_module._reset_protect_cache_for_tests()
    yield
    protect_module._reset_protect_cache_for_tests()


@pytest.fixture
def isolated_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _amount_block_rule(tool_name: str) -> dict[str, object]:
    return {
        "id": f"block-{tool_name}",
        "name": f"Block {tool_name}",
        "enabled": True,
        "severity": "high",
        "action": "block",
        "tools": [tool_name],
        "conditions": [
            {
                "field": "arguments.amount",
                "operator": "greater_than",
                "value": 1000,
            }
        ],
    }


async def test_protect_wraps_arrays(isolated_cwd):
    _ = isolated_cwd
    tools = [MockTool("tool_a", "a"), MockTool("tool_b", "b")]

    wrapped = await protect(tools, rules=[], log_level="silent")

    assert isinstance(wrapped, list)
    assert len(wrapped) == 2
    assert await wrapped[0].handler({}) == "a"
    assert await wrapped[1].handler({}) == "b"


async def test_protect_wraps_single_tool(isolated_cwd):
    _ = isolated_cwd
    tool = MockTool("single_tool", "single")

    wrapped = await protect(tool, rules=[], log_level="silent")

    assert isinstance(wrapped, MockTool)
    assert await wrapped.handler({}) == "single"


async def test_protect_pack_uses_financial_rules(isolated_cwd):
    _ = isolated_cwd
    tool = MockTool("transfer_funds")

    wrapped = await protect([tool], pack="financial", mode="strict", log_level="silent")

    with pytest.raises(ToolCallDeniedError):
        await wrapped[0].handler({"amount": 15000, "currency": "USD"})


async def test_protect_api_key_uses_init_path(isolated_cwd, monkeypatch: pytest.MonkeyPatch):
    _ = isolated_cwd
    tool = MockTool("cloud_tool")
    init_mock = AsyncMock(return_value=FakeVeto())
    monkeypatch.setattr(protect_module.Veto, "init", init_mock)

    await protect([tool], api_key="veto_xxx", log_level="silent")

    init_mock.assert_awaited_once()


async def test_protect_rules_uses_from_rules(isolated_cwd, monkeypatch: pytest.MonkeyPatch):
    _ = isolated_cwd
    tool = MockTool("transfer_funds")
    from_rules_mock = MagicMock(return_value=FakeVeto())
    monkeypatch.setattr(protect_module.Veto, "from_rules", from_rules_mock)

    await protect([tool], rules=[_amount_block_rule("transfer_funds")], log_level="silent")

    assert from_rules_mock.call_count == 1


async def test_protect_stream_options_map_to_decision_stream_logger(
    isolated_cwd, monkeypatch: pytest.MonkeyPatch
):
    _ = isolated_cwd
    tool = MockTool("stream_tool")
    from_rules_mock = MagicMock(return_value=FakeVeto())
    monkeypatch.setattr(protect_module.Veto, "from_rules", from_rules_mock)

    await protect(
        [tool],
        rules=[],
        stream=True,
        stream_mode="verbose",
        log_level="silent",
    )

    assert from_rules_mock.call_count == 1
    assert from_rules_mock.call_args.kwargs["log_level"] == "stream"
    assert from_rules_mock.call_args.kwargs["stream_mode"] == "verbose"


async def test_protect_init_path_receives_decision_stream_settings(
    isolated_cwd, monkeypatch: pytest.MonkeyPatch
):
    _ = isolated_cwd
    tool = MockTool("cloud_tool")
    init_mock = AsyncMock(return_value=FakeVeto())
    monkeypatch.setattr(protect_module.Veto, "init", init_mock)

    await protect(
        [tool],
        api_key="veto_xxx",
        stream=True,
        stream_mode="verbose",
        log_level="silent",
    )

    init_mock.assert_awaited_once()
    veto_options = init_mock.await_args.args[0]
    assert veto_options.api_key == "veto_xxx"
    assert veto_options.log_level == "stream"
    assert veto_options.stream_mode == "verbose"


async def test_protect_log_mode_allows(isolated_cwd):
    _ = isolated_cwd
    tool = MockTool("transfer_funds", "executed")

    wrapped = await protect(
        [tool],
        rules=[_amount_block_rule("transfer_funds")],
        mode="log",
        log_level="silent",
    )

    assert await wrapped[0].handler({"amount": 2000}) == "executed"


async def test_protect_passes_shadow_mode_through_without_aliasing(
    isolated_cwd, monkeypatch: pytest.MonkeyPatch
):
    _ = isolated_cwd
    tool = MockTool("transfer_funds")
    from_rules_mock = MagicMock(return_value=FakeVeto())
    monkeypatch.setattr(protect_module.Veto, "from_rules", from_rules_mock)

    await protect(
        [tool],
        rules=[],
        mode="shadow",
        log_level="silent",
    )

    assert from_rules_mock.call_count == 1
    assert from_rules_mock.call_args.kwargs["mode"] == "shadow"


async def test_protect_heuristics_detect_financial_pack(isolated_cwd):
    _ = isolated_cwd
    tool = MockTool("transfer_funds")

    wrapped = await protect([tool], log_level="silent")

    with pytest.raises(ToolCallDeniedError):
        await wrapped[0].handler({"amount": 15000, "currency": "USD"})


async def test_protect_picks_packs_by_the_names_in_a_dict(isolated_cwd):
    _ = isolated_cwd

    safe = await protect({"transfer_funds": lambda amount: "sent"}, log_level="silent")

    with pytest.raises(ToolCallDeniedError):
        safe["transfer_funds"](amount=15000)


async def test_protect_heuristics_detect_browser_pack(isolated_cwd):
    _ = isolated_cwd
    tool = MockTool("navigate")

    wrapped = await protect([tool], log_level="silent")

    with pytest.raises(ToolCallDeniedError):
        await wrapped[0].handler({"url": "javascript:alert(1)"})


async def test_protect_no_pattern_uses_safe_defaults_in_log_mode(
    isolated_cwd, monkeypatch: pytest.MonkeyPatch
):
    _ = isolated_cwd
    tool = MockTool("unknown_tool", "allowed")
    from_rules_mock = MagicMock(return_value=FakeVeto())
    monkeypatch.setattr(protect_module.Veto, "from_rules", from_rules_mock)

    await protect([tool], log_level="silent")

    assert from_rules_mock.call_count == 1
    assert from_rules_mock.call_args.kwargs["mode"] == "log"
    assert any(
        rule["id"] == "safe-defaults-warn-destructive-shell"
        and rule["action"] == "warn"
        for rule in from_rules_mock.call_args.kwargs["rules"]
    )


async def test_protect_no_pattern_observe_mode_allows_unknown_tools(isolated_cwd):
    _ = isolated_cwd
    tool = MockTool("unknown_tool", "allowed")

    wrapped = await protect([tool], log_level="silent")

    assert await wrapped[0].handler({"anything": True}) == "allowed"


async def test_protect_re_evaluates_heuristics_after_no_options_safe_defaults(isolated_cwd):
    _ = isolated_cwd
    passthrough_tool = MockTool("unknown_tool", "allowed")
    transfer_tool = MockTool("transfer_funds")

    first_wrapped = await protect([passthrough_tool])
    assert await first_wrapped[0].handler({"anything": True}) == "allowed"

    second_wrapped = await protect([transfer_tool])
    with pytest.raises(ToolCallDeniedError):
        await second_wrapped[0].handler({"amount": 15000, "currency": "USD"})


async def test_protect_reuses_cache_for_identical_options(
    isolated_cwd, monkeypatch: pytest.MonkeyPatch
):
    _ = isolated_cwd
    tool = MockTool("cached_tool")
    from_rules_mock = MagicMock(return_value=FakeVeto())
    monkeypatch.setattr(protect_module.Veto, "from_rules", from_rules_mock)

    await protect([tool], rules=[], log_level="silent")
    await protect([tool], rules=[], log_level="silent")

    assert from_rules_mock.call_count == 1


async def test_protect_creates_new_instance_when_decision_stream_settings_change(
    isolated_cwd, monkeypatch: pytest.MonkeyPatch
):
    _ = isolated_cwd
    tool = MockTool("cached_tool")
    from_rules_mock = MagicMock(return_value=FakeVeto())
    monkeypatch.setattr(protect_module.Veto, "from_rules", from_rules_mock)

    await protect([tool], rules=[], log_level="silent")
    await protect([tool], rules=[], stream=True, stream_mode="verbose", log_level="silent")

    assert from_rules_mock.call_count == 2


async def test_protect_creates_new_instance_when_mode_changes(
    isolated_cwd, monkeypatch: pytest.MonkeyPatch
):
    _ = isolated_cwd
    tool = MockTool("cached_tool")
    from_rules_mock = MagicMock(return_value=FakeVeto())
    monkeypatch.setattr(protect_module.Veto, "from_rules", from_rules_mock)

    await protect([tool], rules=[], log_level="silent")
    await protect([tool], rules=[], mode="log", log_level="silent")

    assert from_rules_mock.call_count == 2


async def test_wrapped_tool_validates_before_execution_and_throws_on_deny(isolated_cwd):
    _ = isolated_cwd
    tool = MockTool("transfer_funds", "should-not-run")

    wrapped = await protect(
        [tool],
        rules=[_amount_block_rule("transfer_funds")],
        mode="strict",
        log_level="silent",
    )

    with pytest.raises(ToolCallDeniedError):
        await wrapped[0].handler({"amount": 5000})

    assert tool.calls == 0


async def test_protect_accepts_budget_and_costs_kwargs(isolated_cwd):
    _ = isolated_cwd
    tool = MockTool("budget_tool", "ok")

    wrapped = await protect(
        [tool],
        rules=[],
        budget={"max": 25, "currency": "USD"},
        costs={"budget_tool": 2},
        log_level="silent",
    )

    assert await wrapped[0].handler({}) == "ok"


BLOCK_SEND = {"id": "stop-send", "name": "Stop send", "action": "block", "tools": ["send"]}


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"mode": "strict"},
        {"config_dir": "./veto"},
        {"config_dir": Path("veto")},
        {"config_dir": "veto/../veto"},
        {"api_key": "k"},
        {"endpoint": "http://127.0.0.1:1"},
    ],
    ids=str,
)
async def test_protect_uses_the_rules_of_the_folder_it_is_called_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]
) -> None:
    for name, rules in (("open", []), ("closed", [BLOCK_SEND])):
        (tmp_path / name / "veto" / "rules").mkdir(parents=True)
        (tmp_path / name / "veto" / "veto.config.yaml").write_text("validation: {mode: local}\n")
        (tmp_path / name / "veto" / "rules" / "send.yaml").write_text(json.dumps({"version": "1.0", "rules": rules}))

    async def runs_in(name: str) -> bool:
        monkeypatch.chdir(tmp_path / name)
        tool = MockTool("send")
        [checked] = await protect([tool], log_level="silent", **options)
        try:
            await checked.handler({})
        except ToolCallDeniedError:
            pass
        return tool.calls == 1

    assert [await runs_in(name) for name in ("open", "closed", "open")] == [True, False, True]


@pytest.mark.parametrize("in_project", [True, False])
async def test_protect_follows_the_environment(
    isolated_cwd: Path, monkeypatch: pytest.MonkeyPatch, in_project: bool
) -> None:
    rule = {**BLOCK_SEND, "agents": ["intern"]}
    (isolated_cwd / "veto" / "rules").mkdir(parents=True)
    (isolated_cwd / "veto" / "veto.config.yaml").write_text("validation: {mode: local}\n")
    (isolated_cwd / "veto" / "rules" / "send.yaml").write_text(json.dumps({"version": "1.0", "rules": [rule]}))
    options: dict[str, Any] = {} if in_project else {"rules": [rule], "log_level": "silent"}

    async def runs(**environment: str) -> bool:
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        tool = MockTool("send")
        [checked] = await protect([tool], **options)
        try:
            await checked.handler({})
        except ToolCallDeniedError:
            pass
        return tool.calls == 1

    assert await runs(VETO_AGENT_ID="intern", VETO_MODE="log")
    assert not await runs(VETO_MODE="strict")
    assert await runs(VETO_AGENT_ID="manager")


UNKNOWN_OPTIONS: dict[str, tuple[dict[str, Any], str]] = {
    "misspelled": ({"rule": [BLOCK_SEND]}, 'doesn\'t know the option "rule". Did you mean "rules"?'),
    "TypeScript name": ({"configDir": "./veto"}, 'doesn\'t know the option "configDir". Did you mean "config_dir"?'),
    "next to rules": ({"rules": [], "output_rules": [{}]}, 'doesn\'t know the option "output_rules"'),
    "nothing like it": ({"zzz": 1}, "Use rules, pack, config_dir"),
    "pack in a list": ({"pack": ["@veto/financal"]}, 'It\'s [\'@veto/financal\']. Did you mean "financial"?'),
    "unknown pack in a list": ({"pack": ["@veto/zzz"]}, "Use safe-defaults, coding-agent"),
}


@pytest.mark.parametrize("case", UNKNOWN_OPTIONS)
async def test_protect_refuses_an_option_it_does_not_know(isolated_cwd: Path, case: str) -> None:
    options, says = UNKNOWN_OPTIONS[case]
    await protect([MockTool("send")], rules=[], log_level="silent")
    for _ in range(2):
        with pytest.raises(TypeError) as refused:
            await protect([MockTool("send")], log_level="silent", **options)
        assert says in str(refused.value)


@pytest.mark.parametrize("chosen_in", ["option", "environment"])
@pytest.mark.parametrize("mode", ["log", "shadow"])
@pytest.mark.parametrize("case", UNKNOWN_OPTIONS)
async def test_protect_only_warns_about_it_in_the_modes_that_never_stop_a_tool(
    isolated_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    mode: str,
    chosen_in: str,
) -> None:
    options, says = UNKNOWN_OPTIONS[case]
    if chosen_in == "option":
        options = {**options, "mode": mode}
    else:
        monkeypatch.setenv("VETO_MODE", mode)

    [checked] = await protect([MockTool("send")], log_level="warn", **options)

    assert await checked.handler({}) == "ok"
    assert "".join(capsys.readouterr()).count(says) == 1


def _answer(decision: str) -> Any:
    def validate(context: ValidationContext) -> ValidationResult:
        return ValidationResult(decision=decision, reason="the validator said so")  # type: ignore[arg-type]

    return validate


@pytest.mark.parametrize(
    "options",
    [{"rules": []}, {}, {"pack": "coding-agent"}, {"config_dir": "./veto"}, {"mode": "strict"}],
    ids=str,
)
@pytest.mark.parametrize("named", [True, False])
async def test_protect_runs_the_validators_it_gets(isolated_cwd: Path, options: dict[str, Any], named: bool) -> None:
    if "config_dir" in options:
        (isolated_cwd / "veto" / "rules").mkdir(parents=True)
        (isolated_cwd / "veto" / "veto.config.yaml").write_text("validation: {mode: local}\n")
        (isolated_cwd / "veto" / "rules" / "none.yaml").write_text('version: "1.0"\nrules: []\n')

    async def run(decision: str) -> str:
        validate = _answer(decision)
        validators = [NamedValidator(name="mine", validate=validate)] if named else [validate]
        [checked] = await protect([MockTool("send")], log_level="silent", validators=iter(validators), **options)
        return await checked.handler({})

    assert await run("allow") == "ok"
    with pytest.raises(ToolCallDeniedError, match="the validator said so"):
        await run("deny")
    assert await run("allow") == "ok"


@pytest.mark.parametrize(
    ("bundle", "says"),
    [
        ({"rule": [BLOCK_SEND], "output_rules": []}, 'doesn\'t know "rule" in a bundle. Did you mean "rules"?'),
        ({"rule": []}, 'doesn\'t know "rule" in a bundle'),
        ({"outputRules": [], "rules": []}, 'Did you mean "output_rules"?'),
        ({"extends": "@veto/financial", "rules": []}, 'doesn\'t know "extends" in a bundle. Use rules, output_rules'),
    ],
)
async def test_local_refuses_a_bundle_key_it_does_not_know(
    capsys: pytest.CaptureFixture[str], bundle: dict[str, Any], says: str
) -> None:
    with pytest.raises(TypeError) as refused:
        Veto.local(bundle=bundle, log_level="silent")
    assert says in str(refused.value)

    for mode in ("log", "shadow"):
        Veto.local(bundle=bundle, mode=mode, log_level="warn")  # type: ignore[arg-type]
        assert says in "".join(capsys.readouterr())


async def test_local_reads_a_bundle_with_the_fields_of_a_rule_file() -> None:
    bundle = {"version": "1.0", "name": "mine", "description": "No emails", "rules": [BLOCK_SEND], "economic": {}}
    assert (await Veto.local(bundle=bundle, log_level="silent").guard("send", {})).decision == "deny"
