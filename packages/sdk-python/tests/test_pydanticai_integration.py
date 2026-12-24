"""
Tests for PydanticAI integration wrappers.
"""

from __future__ import annotations

import importlib
import sys
import types
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, Optional
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, Field

from veto import Veto
from veto.core.interceptor import ToolCallDeniedError
from veto.types.config import NamedValidator, ValidationContext, ValidationResult

MODULE_PATH = "veto.integrations.pydanticai.integration"
PACKAGE_PATH = "veto.integrations.pydanticai"

APPROVAL_RULE = {
    "id": "approve-transfers",
    "name": "Approve transfers",
    "action": "require_approval",
    "tools": ["transfer_funds"],
    "conditions": [{"field": "arguments.amount", "operator": "greater_than", "value": 1000}],
}


def _reset_pydanticai_integration_modules() -> None:
    sys.modules.pop(MODULE_PATH, None)
    sys.modules.pop(PACKAGE_PATH, None)


def _load_pydanticai_integration() -> types.ModuleType:
    _reset_pydanticai_integration_modules()
    return importlib.import_module(MODULE_PATH)


def _install_fake_pydanticai(monkeypatch: pytest.MonkeyPatch) -> None:
    pydantic_ai_module = types.ModuleType("pydantic_ai")
    pydantic_ai_module.__version__ = "0.0.0"
    monkeypatch.setitem(sys.modules, "pydantic_ai", pydantic_ai_module)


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


class TestPydanticAIIntegration:
    async def test_wrap_pydanticai_tool_validates_before_calling_handler(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_pydanticai(monkeypatch)
        integration = _load_pydanticai_integration()
        events: list[str] = []

        async def transfer_funds(amount: float, to_account: str) -> str:
            events.append("handler")
            return f"Transferred ${amount} to {to_account}"

        async def guard(tool_name: str, args_dict: dict[str, object]) -> SimpleNamespace:
            events.append("guard")
            assert tool_name == "transfer_funds"
            assert args_dict == {"amount": 200.0, "to_account": "ACC-001"}
            return _make_guard_result("allow")

        veto = SimpleNamespace(guard=AsyncMock(side_effect=guard))
        wrapped_handler = integration.wrap_pydanticai_tool(
            veto,
            "transfer_funds",
            transfer_funds,
        )

        result = await wrapped_handler(amount=200.0, to_account="ACC-001")

        assert result == "Transferred $200.0 to ACC-001"
        assert events == ["guard", "handler"]
        veto.guard.assert_awaited_once_with(
            "transfer_funds",
            {"amount": 200.0, "to_account": "ACC-001"},
        )

    async def test_denied_pydanticai_tool_call_raises_tool_call_denied_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_pydanticai(monkeypatch)
        integration = _load_pydanticai_integration()

        async def transfer_funds(amount: float, to_account: str) -> str:
            return f"Transferred ${amount} to {to_account}"

        veto = SimpleNamespace(
            guard=AsyncMock(
                return_value=_make_guard_result(
                    "deny",
                    "Transfer amount violates policy",
                )
            )
        )
        wrapped_handler = integration.wrap_pydanticai_tool(
            veto,
            "transfer_funds",
            transfer_funds,
        )

        with pytest.raises(ToolCallDeniedError) as exc_info:
            await wrapped_handler(amount=5000.0, to_account="ACC-001")

        assert exc_info.value.tool_name == "transfer_funds"
        assert exc_info.value.reason == "Transfer amount violates policy"
        assert exc_info.value.validation_result.reason == "Transfer amount violates policy"
        veto.guard.assert_awaited_once_with(
            "transfer_funds",
            {"amount": 5000.0, "to_account": "ACC-001"},
        )

    async def test_stops_a_call_that_needs_approval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_fake_pydanticai(monkeypatch)
        integration = _load_pydanticai_integration()
        sent: list[int] = []

        async def transfer_funds(ctx: object, amount: int) -> None:
            sent.append(amount)

        def wrap(mode: str) -> Any:
            veto = Veto.from_rules(rules=[APPROVAL_RULE], mode=mode, log_level="silent")
            return integration.wrap_pydanticai_tool(veto, "transfer_funds", transfer_funds)

        with pytest.raises(ToolCallDeniedError, match="Approval required"):
            await wrap("strict")(object(), amount=12000)
        assert sent == []

        await wrap("log")(object(), amount=12000)
        await wrap("shadow")(object(), amount=12000)
        assert sent == [12000, 12000]

    async def test_a_handler_that_calls_another_with_the_same_arguments_does_not_skip_its_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_pydanticai(monkeypatch)
        integration = _load_pydanticai_integration()
        rule = {"id": "keep-accounts", "name": "Keep accounts", "action": "block", "tools": ["delete_account"]}
        veto = Veto.from_rules(rules=[rule], mode="strict", log_level="silent")
        deleted: list[str] = []

        async def delete_account(account: str) -> None:
            deleted.append(account)

        checked_delete = integration.wrap_pydanticai_tool(veto, "delete_account", delete_account)

        async def close(account: str) -> None:
            await checked_delete(account)

        with pytest.raises(ToolCallDeniedError, match="Keep accounts"):
            await integration.wrap_pydanticai_tool(veto, "close", close)("ann")
        assert deleted == []

    async def test_shadow_denied_pydanticai_tool_call_does_not_raise(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_pydanticai(monkeypatch)
        integration = _load_pydanticai_integration()

        async def transfer_funds(amount: float, to_account: str) -> str:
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
        wrapped_handler = integration.wrap_pydanticai_tool(
            veto,
            "transfer_funds",
            transfer_funds,
        )

        result = await wrapped_handler(amount=5000.0, to_account="ACC-001")
        assert result == "Transferred $5000.0 to ACC-001"

    async def test_allowed_pydanticai_tool_call_returns_handler_result(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_pydanticai(monkeypatch)
        integration = _load_pydanticai_integration()

        async def get_balance(account_id: str) -> str:
            return f"Balance for {account_id}: $5,000"

        veto = SimpleNamespace(guard=AsyncMock(return_value=_make_guard_result("allow")))
        wrapped_handler = integration.wrap_pydanticai_tool(
            veto,
            "get_balance",
            get_balance,
        )

        result = await wrapped_handler(account_id="ACC-001")

        assert result == "Balance for ACC-001: $5,000"
        veto.guard.assert_awaited_once_with(
            "get_balance",
            {"account_id": "ACC-001"},
        )

    async def test_create_veto_tool_decorator_works_as_decorator(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_pydanticai(monkeypatch)
        integration = _load_pydanticai_integration()

        veto = SimpleNamespace(guard=AsyncMock(return_value=_make_guard_result("allow")))
        decorator = integration.create_veto_tool_decorator(veto, "transfer_funds")

        @decorator
        async def transfer_funds(amount: float, to_account: str) -> str:
            return f"Transferred ${amount} to {to_account}"

        result = await transfer_funds(amount=75.0, to_account="ACC-100")

        assert result == "Transferred $75.0 to ACC-100"
        veto.guard.assert_awaited_once_with(
            "transfer_funds",
            {"amount": 75.0, "to_account": "ACC-100"},
        )

    async def test_decorator_builds_args_dict_from_function_kwargs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_fake_pydanticai(monkeypatch)
        integration = _load_pydanticai_integration()

        veto = SimpleNamespace(guard=AsyncMock(return_value=_make_guard_result("allow")))

        @integration.create_veto_tool_decorator(veto, "transfer_funds")
        async def transfer_funds(amount: float, to_account: str, reason: str) -> str:
            return f"Transferred ${amount} to {to_account} ({reason})"

        await transfer_funds(
            amount=125.0,
            to_account="ACC-555",
            reason="invoice payment",
        )

        veto.guard.assert_awaited_once_with(
            "transfer_funds",
            {
                "amount": 125.0,
                "to_account": "ACC-555",
                "reason": "invoice payment",
            },
        )


class RunContext:
    pass


class Transfer(BaseModel, populate_by_name=True):
    amount: float = Field(alias="amountUsd")
    to_account: str = "ACC-001"


@dataclass
class FunctionSchema:
    function: Callable[..., Any]
    single_arg_name: Optional[str] = "transfer"

    async def call(self, args_dict: dict[str, Any], ctx: Any) -> Any:
        return await self.function(ctx, **args_dict)


@dataclass
class Tool:
    function: Callable[..., Any]
    name: str = "transfer_funds"
    function_schema: Any = field(init=False)

    def __post_init__(self) -> None:
        self.function_schema = FunctionSchema(self.function)


Tool.__module__ = "pydantic_ai.tools"
Call = Callable[[Transfer], Any]


def _wrap_tool(veto: Veto, handler: Callable[..., Any]) -> Call:
    schema = veto.wrap([Tool(handler)])[0].function_schema
    return lambda transfer: schema.call({"transfer": transfer}, RunContext())


def _wrap_function(veto: Veto, handler: Callable[..., Any]) -> Call:
    safe = veto.wrap([handler])[0]
    return lambda transfer: safe(RunContext(), transfer)


def _decorate(veto: Veto, handler: Callable[..., Any]) -> Call:
    safe = _load_pydanticai_integration().create_veto_tool_decorator(veto, "transfer_funds")(handler)
    return lambda transfer: safe(RunContext(), transfer=transfer)


@pytest.mark.parametrize("wrap", [_wrap_tool, _wrap_function, _decorate])
class TestOneModelAsTheOnlyParameter:
    @pytest.mark.parametrize("name", ["amount", "amountUsd", "transfer.amount"])
    async def test_rules_match_the_names_the_model_writes(
        self, monkeypatch: pytest.MonkeyPatch, wrap: Callable[..., Call], name: str
    ) -> None:
        _install_fake_pydanticai(monkeypatch)
        sent: list[Transfer] = []

        async def transfer_funds(ctx: RunContext, transfer: Transfer) -> None:
            sent.append(transfer)

        condition = {"field": f"arguments.{name}", "operator": "greater_than", "value": 1000}
        rule = {**APPROVAL_RULE, "action": "block", "conditions": [condition]}
        seen: list[dict[str, Any]] = []
        spy = NamedValidator(
            name="spy",
            priority=1,
            validate=lambda context: seen.append(context.arguments) or ValidationResult(decision="allow"),
        )
        call = wrap(Veto.from_rules(rules=[rule], validators=[spy], log_level="silent"), transfer_funds)

        with pytest.raises(ToolCallDeniedError, match="Approve transfers"):
            await call(Transfer(amount=5000))
        await call(Transfer(amount=10))

        assert sent == [Transfer(amount=10)]
        fields = {"amount": 10, "to_account": "ACC-001"}
        assert seen[-1] == {"amountUsd": 10, **fields, "transfer": fields}

    async def test_the_tool_gets_what_a_validator_changed_under_any_name(
        self, monkeypatch: pytest.MonkeyPatch, wrap: Callable[..., Call]
    ) -> None:
        _install_fake_pydanticai(monkeypatch)
        sent: list[Transfer] = []

        async def transfer_funds(ctx: RunContext, transfer: Transfer) -> None:
            sent.append(transfer)

        def write(name: str) -> Callable[[ValidationContext], ValidationResult]:
            def validate(context: ValidationContext) -> ValidationResult:
                arguments = context.arguments["transfer"] if name == "transfer.amount" else context.arguments
                arguments[name.removeprefix("transfer.")] = 5
                return ValidationResult(decision="allow")

            return validate

        def replace_with(arguments: dict[str, Any]) -> Callable[[ValidationContext], ValidationResult]:
            return lambda context: ValidationResult(decision="modify", modified_arguments=arguments)

        validators = [write("amount"), write("amountUsd"), write("transfer.amount")]
        if wrap is not _decorate:
            # The decorator goes through guard(), which doesn't return the arguments of a "modify".
            validators.append(replace_with({"amount": 5, "to_account": "ACC-002"}))
            validators.append(replace_with({"transfer": {"amount": 5, "to_account": "ACC-002"}}))
        for validate in validators:
            validator = NamedValidator(name="cap", validate=validate)
            veto = Veto.from_rules(rules=[], validators=[validator], log_level="silent")
            await wrap(veto, transfer_funds)(Transfer(amount=5000, to_account="ACC-002"))

        assert sent == [Transfer(amount=5, to_account="ACC-002")] * len(validators)
