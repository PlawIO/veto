"""
Tests for CrewAI integration wrappers.
"""

from __future__ import annotations

import builtins
import importlib
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from veto import Veto
from veto.core.interceptor import ToolCallDeniedError
from veto.core.tool_functions import UncheckableToolError

MODULE_PATH = "veto.integrations.crewai.integration"
PACKAGE_PATH = "veto.integrations.crewai"

APPROVAL_RULE = {
    "id": "approve-transfers",
    "name": "Approve transfers",
    "action": "require_approval",
    "tools": ["transfer_funds"],
    "conditions": [{"field": "arguments.amount", "operator": "greater_than", "value": 1000}],
}


def _reset_crewai_integration_modules() -> None:
    sys.modules.pop(MODULE_PATH, None)
    sys.modules.pop(PACKAGE_PATH, None)


def _load_crewai_integration() -> types.ModuleType:
    _reset_crewai_integration_modules()
    return importlib.import_module(MODULE_PATH)


def _install_fake_crewai(monkeypatch: pytest.MonkeyPatch) -> type:
    crewai_module = types.ModuleType("crewai")
    tools_module = types.ModuleType("crewai.tools")

    class BaseTool:
        name = "base_tool"
        args_schema = SimpleNamespace(model_fields={})

    tools_module.BaseTool = BaseTool
    crewai_module.tools = tools_module

    monkeypatch.setitem(sys.modules, "crewai", crewai_module)
    monkeypatch.setitem(sys.modules, "crewai.tools", tools_module)

    return BaseTool


def _make_guard_result(
    decision: str,
    reason: str | None = None,
    *,
    shadow: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        decision=decision,
        reason=reason,
        rule_id=None,
        severity=None,
        approval_id=None,
        shadow=shadow if shadow else None,
    )


class TestCrewAIIntegration:
    async def test_wrap_crewai_tools_validates_before_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        BaseTool = _install_fake_crewai(monkeypatch)
        integration = _load_crewai_integration()
        events: list[str] = []

        class TransferArgs:
            model_fields = {"amount": object(), "to_account": object()}

        class TransferTool(BaseTool):
            name = "transfer_funds"
            args_schema = TransferArgs

            def _run(self, amount: float, to_account: str) -> str:
                events.append("run")
                return f"Transferred ${amount} to {to_account}"

        async def guard(tool_name: str, args_dict: dict[str, object]) -> SimpleNamespace:
            events.append("guard")
            assert tool_name == "transfer_funds"
            assert args_dict == {"amount": 250.0, "to_account": "ACC-001"}
            return _make_guard_result("allow")

        veto = SimpleNamespace(guard=AsyncMock(side_effect=guard))
        wrapped_tool = integration.wrap_crewai_tools(veto, [TransferTool()])[0]

        result = wrapped_tool._run(250.0, "ACC-001")

        assert result == "Transferred $250.0 to ACC-001"
        assert events == ["guard", "run"]
        veto.guard.assert_awaited_once_with(
            "transfer_funds",
            {"amount": 250.0, "to_account": "ACC-001"},
        )

    async def test_denied_crewai_tool_call_raises_tool_call_denied_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        BaseTool = _install_fake_crewai(monkeypatch)
        integration = _load_crewai_integration()

        class TransferArgs:
            model_fields = {"amount": object(), "to_account": object()}

        class TransferTool(BaseTool):
            name = "transfer_funds"
            args_schema = TransferArgs

            def _run(self, amount: float, to_account: str) -> str:
                return f"Transferred ${amount} to {to_account}"

        veto = SimpleNamespace(
            guard=AsyncMock(
                return_value=_make_guard_result(
                    "deny",
                    "Amount exceeds policy threshold",
                )
            )
        )
        wrapped_tool = integration.wrap_crewai_tools(veto, [TransferTool()])[0]

        with pytest.raises(ToolCallDeniedError) as exc_info:
            wrapped_tool._run(5000.0, "ACC-001")

        assert exc_info.value.tool_name == "transfer_funds"
        assert exc_info.value.reason == "Amount exceeds policy threshold"
        assert exc_info.value.validation_result.reason == "Amount exceeds policy threshold"
        veto.guard.assert_awaited_once_with(
            "transfer_funds",
            {"amount": 5000.0, "to_account": "ACC-001"},
        )

    @pytest.mark.parametrize("function", ["_run", "run"])
    async def test_stops_a_call_that_needs_approval_whichever_function_runs_it(
        self, monkeypatch: pytest.MonkeyPatch, function: str
    ) -> None:
        BaseTool = _install_fake_crewai(monkeypatch)
        BaseTool.__module__ = "crewai.tools.base_tool"
        integration = _load_crewai_integration()
        sent: list[int] = []

        class TransferTool(BaseTool):
            name = "transfer_funds"

            def _run(self, amount: int) -> None:
                sent.append(amount)

            def run(self, amount: int) -> None:
                self._run(amount=amount)

        def wrap(mode: str) -> object:
            veto = Veto.from_rules(rules=[APPROVAL_RULE], mode=mode, log_level="silent")
            return integration.wrap_crewai_tools(veto, [TransferTool()])[0]

        with pytest.raises(ToolCallDeniedError, match="Approval required"):
            getattr(wrap("strict"), function)(amount=12000)
        assert sent == []

        getattr(wrap("log"), function)(amount=12000)
        getattr(wrap("shadow"), function)(amount=12000)
        assert sent == [12000, 12000]

    async def test_checks_tools_that_are_not_a_base_tool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_crewai(monkeypatch)
        integration = _load_crewai_integration()
        sent: list[int] = []

        class CrewStructuredTool:
            name = "transfer_funds"

            def __init__(self) -> None:
                self.func = lambda amount: sent.append(amount)

            def invoke(self, input: dict[str, int]) -> None:
                self.func(**input)

        def transfer_funds(amount: int) -> None:
            sent.append(amount)

        CrewStructuredTool.__module__ = "crewai.tools.structured_tool"
        veto = Veto.from_rules(rules=[APPROVAL_RULE], mode="strict", log_level="silent")
        tool, function = integration.wrap_crewai_tools(veto, [CrewStructuredTool(), transfer_funds])

        with pytest.raises(ToolCallDeniedError, match="Approval required"):
            tool.invoke({"amount": 12000})
        with pytest.raises(ToolCallDeniedError, match="Approval required"):
            function(amount=12000)
        assert sent == []

        tool.invoke({"amount": 10})
        function(amount=20)
        assert sent == [10, 20]

    def test_strict_mode_refuses_a_tool_it_cannot_check(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _install_fake_crewai(monkeypatch)
        integration = _load_crewai_integration()
        definition = {"name": "ask_user", "input_schema": {}}

        class Mailer:
            name = "send_email"

            def deliver(self) -> None: ...

        mailer = Mailer()

        def wrap(mode: str, tool: object) -> object:
            veto = Veto.from_rules(rules=[APPROVAL_RULE], mode=mode, log_level="silent")
            return integration.wrap_crewai_tools(veto, [tool])[0]

        with pytest.raises(UncheckableToolError, match="can't check send_email"):
            wrap("strict", mailer)
        assert wrap("log", mailer) is mailer
        assert "can't check send_email" in caplog.text
        assert wrap("strict", definition) is definition

    async def test_shadow_denied_crewai_tool_call_does_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        BaseTool = _install_fake_crewai(monkeypatch)
        integration = _load_crewai_integration()

        class TransferArgs:
            model_fields = {"amount": object(), "to_account": object()}

        class TransferTool(BaseTool):
            name = "transfer_funds"
            args_schema = TransferArgs

            def _run(self, amount: float, to_account: str) -> str:
                return f"Transferred ${amount} to {to_account}"

        veto = SimpleNamespace(
            guard=AsyncMock(
                return_value=_make_guard_result(
                    "deny",
                    "Would block in strict",
                    shadow=True,
                )
            )
        )
        wrapped_tool = integration.wrap_crewai_tools(veto, [TransferTool()])[0]

        result = wrapped_tool._run(5000.0, "ACC-001")
        assert result == "Transferred $5000.0 to ACC-001"

    async def test_allowed_crewai_tool_call_executes_run_and_returns_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        BaseTool = _install_fake_crewai(monkeypatch)
        integration = _load_crewai_integration()

        class BalanceArgs:
            model_fields = {"account_id": object()}

        class GetBalanceTool(BaseTool):
            name = "get_balance"
            args_schema = BalanceArgs

            def _run(self, account_id: str) -> str:
                return f"Balance for {account_id}: $5,000"

        veto = SimpleNamespace(guard=AsyncMock(return_value=_make_guard_result("allow")))
        wrapped_tool = integration.wrap_crewai_tools(veto, [GetBalanceTool()])[0]

        result = wrapped_tool._run("ACC-001")

        assert result == "Balance for ACC-001: $5,000"
        veto.guard.assert_awaited_once_with(
            "get_balance",
            {"account_id": "ACC-001"},
        )

    def test_names_the_values_of_a_run_that_takes_any_arguments(self, monkeypatch: pytest.MonkeyPatch) -> None:
        BaseTool = _install_fake_crewai(monkeypatch)
        BaseTool.__module__ = "crewai.tools.base_tool"
        integration = _load_crewai_integration()
        ran: list[tuple[tuple[object, ...], dict[str, object]]] = []

        class TransferTool(BaseTool):
            name = "transfer_funds"
            args_schema = SimpleNamespace(model_fields={"amount": object(), "to_account": object()})

            def _run(self, *args: object, **kwargs: object) -> str:
                ran.append((args, kwargs))
                return "sent"

        rule = {**APPROVAL_RULE, "action": "block"}
        tool = integration.wrap_crewai_tools(Veto.from_rules(rules=[rule], log_level="silent"), [TransferTool()])[0]

        for args, kwargs in (((5000,), {}), ((5000, "ACC-001"), {}), ((5000,), {"to_account": "ACC-001"})):
            with pytest.raises(ToolCallDeniedError, match="Approve transfers"):
                tool._run(*args, **kwargs)
        assert ran == []

        assert tool._run(10, "ACC-001", note="rent") == "sent"
        assert ran == [((10, "ACC-001"), {"note": "rent"})]

    async def test_async_arun_is_wrapped_when_present(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        BaseTool = _install_fake_crewai(monkeypatch)
        integration = _load_crewai_integration()

        class TransferArgs:
            model_fields = {"amount": object(), "to_account": object()}

        class AsyncTransferTool(BaseTool):
            name = "transfer_funds"
            args_schema = TransferArgs

            def _run(self, amount: float, to_account: str) -> str:
                return f"Transferred ${amount} to {to_account}"

            async def _arun(self, amount: float, to_account: str) -> str:
                return f"ASYNC transfer ${amount} to {to_account}"

        veto = SimpleNamespace(guard=AsyncMock(return_value=_make_guard_result("allow")))
        wrapped_tool = integration.wrap_crewai_tools(veto, [AsyncTransferTool()])[0]

        result = await wrapped_tool._arun(300.0, "ACC-999")

        assert result == "ASYNC transfer $300.0 to ACC-999"
        veto.guard.assert_awaited_once_with(
            "transfer_funds",
            {"amount": 300.0, "to_account": "ACC-999"},
        )

    def test_graceful_import_error_when_crewai_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for module_name in list(sys.modules.keys()):
            if module_name == "crewai" or module_name.startswith("crewai."):
                sys.modules.pop(module_name, None)

        original_import = builtins.__import__

        def guarded_import(
            name: str,
            globals_obj: object = None,
            locals_obj: object = None,
            fromlist: tuple[str, ...] = (),
            level: int = 0,
        ) -> object:
            if name == "crewai" or name.startswith("crewai."):
                raise ImportError("No module named 'crewai'")
            return original_import(name, globals_obj, locals_obj, fromlist, level)

        monkeypatch.setattr(builtins, "__import__", guarded_import)

        integration = _load_crewai_integration()
        veto = SimpleNamespace(guard=AsyncMock(return_value=_make_guard_result("allow")))

        with pytest.raises(ImportError, match="crewai is required for this integration"):
            integration.wrap_crewai_tools(veto, [])
