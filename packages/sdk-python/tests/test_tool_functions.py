"""wrap() and protect() check a tool whichever function a framework calls on it.

Each fake here runs a tool the way its framework does. They follow anthropic 2.25.0,
autogen-core 0.7.5, crewai 1.15.54, google-adk 2.17.1, langchain-core 1.9.6,
openai-agents 0.29.0 and pydantic-ai 2.84.0.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Callable, Optional

import pytest
from pydantic import AfterValidator, BaseModel, Field, HttpUrl, field_serializer, field_validator, model_validator

from veto import ToolCallDeniedError, Veto, protect
from veto.core.tool_functions import UncheckableToolError
from veto.types.config import NamedValidator, ValidationContext, ValidationResult

RULES = [
    {
        "id": "limit-transfers",
        "name": "Limit transfers",
        "action": "block",
        "tools": ["transfer_funds"],
        "conditions": [{"field": "arguments.amount", "operator": "greater_than", "value": 1000}],
    }
]


def create(mode: str = "strict", **options: Any) -> Veto:
    return Veto.from_rules(rules=RULES, mode=mode, log_level="silent", **options)  # type: ignore[arg-type]


def from_package(module: str) -> Callable[[type], type]:
    """Make a fake look like it comes from its framework."""

    def mark(kind: type) -> type:
        kind.__module__ = module
        return kind

    return mark


class Bank:
    """Has the function behind each tool, and knows which transfers went through."""

    def __init__(self) -> None:
        self.sent: list[Any] = []

    def transfer(self) -> Callable[..., str]:
        def transfer_funds(amount: float) -> str:
            self.sent.append(amount)
            return "sent"

        return transfer_funds

    def transfer_async(self) -> Callable[..., Any]:
        async def transfer_funds(amount: float) -> str:
            self.sent.append(amount)
            return "sent"

        return transfer_funds


@from_package("langchain_core.tools.structured")
@dataclass
class LangChainTool:
    func: Optional[Callable[..., Any]] = None
    coroutine: Optional[Callable[..., Any]] = None
    name: str = "transfer_funds"

    def invoke(self, input: dict[str, Any]) -> Any:
        return self.run(input["args"] if input.get("type") == "tool_call" else input)

    async def ainvoke(self, input: dict[str, Any]) -> Any:
        return await self.arun(input["args"] if input.get("type") == "tool_call" else input)

    def run(self, tool_input: dict[str, Any]) -> Any:
        return self._run(**tool_input, run_manager=None)

    async def arun(self, tool_input: dict[str, Any]) -> Any:
        return await self._arun(**tool_input, run_manager=None)

    def _run(self, *args: Any, run_manager: Any = None, **kwargs: Any) -> Any:
        assert self.func is not None
        return self.func(*args, **kwargs)

    async def _arun(self, *args: Any, run_manager: Any = None, **kwargs: Any) -> Any:
        if self.coroutine is not None:
            return await self.coroutine(*args, **kwargs)
        return await asyncio.to_thread(functools.partial(self._run, *args, **kwargs))


class LangChainSubclass(LangChainTool):
    def __init__(self, bank: Bank) -> None:
        super().__init__()
        self.bank = bank

    def _run(self, amount: float, run_manager: Any = None) -> str:
        self.bank.sent.append(amount)
        return "sent"


@from_package("agents.tool")
@dataclass
class OpenAIAgentsTool:
    on_invoke_tool: Callable[[Any, str], Any]
    name: str = "transfer_funds"


def openai_agents_tool(bank: Bank) -> OpenAIAgentsTool:
    async def on_invoke_tool(context: Any, input: str) -> str:
        return bank.transfer()(**json.loads(input))

    return OpenAIAgentsTool(on_invoke_tool)


@from_package("pydantic_ai._function_schema")
@dataclass
class PydanticAISchema:
    function: Callable[..., Any]

    async def call(self, args_dict: dict[str, Any], ctx: Any) -> Any:
        return await self.function(**args_dict)


@from_package("pydantic_ai.tools")
@dataclass
class PydanticAITool:
    function: Callable[..., Any]
    name: str = "transfer_funds"
    function_schema: Any = field(init=False)

    def __post_init__(self) -> None:
        self.function_schema = PydanticAISchema(self.function)


@from_package("autogen_core.tools._base")
class AutoGenBaseTool:
    async def run_json(self, args: dict[str, Any], cancellation_token: Any, call_id: Any = None) -> Any:
        return await self.run(SimpleNamespaceModel(**args), cancellation_token)

    async def run(self, args: Any, cancellation_token: Any) -> Any:
        raise NotImplementedError


class SimpleNamespaceModel(SimpleNamespace):
    """Stands in for the Pydantic model that AutoGen turns the arguments into."""

    def model_dump(self, **_options: Any) -> dict[str, Any]:
        return dict(vars(self))


@from_package("autogen_core.tools._function_tool")
class AutoGenTool(AutoGenBaseTool):
    name = "transfer_funds"

    def __init__(self, function: Callable[..., Any]) -> None:
        self._func = function

    async def run(self, args: Any, cancellation_token: Any) -> Any:
        return self._func(**vars(args))


@from_package("google.adk.tools.function_tool")
class GoogleADKTool:
    def __init__(self, function: Callable[..., Any]) -> None:
        self.func = function
        self.name = "transfer_funds"

    async def run_async(self, *, args: dict[str, Any], tool_context: Any) -> Any:
        accepted = inspect.signature(self.func).parameters
        return await self._invoke_callable(self.func, {k: v for k, v in args.items() if k in accepted})

    async def _invoke_callable(self, target: Callable[..., Any], args: dict[str, Any]) -> Any:
        return await target(**args) if inspect.iscoroutinefunction(target) else target(**args)


@from_package("crewai.tools.base_tool")
@dataclass
class CrewAITool:
    func: Callable[..., Any]
    name: str = "transfer_funds"

    def run(self, *args: Any, **kwargs: Any) -> Any:
        return self._run(*args, **kwargs)

    def _run(self, *args: Any, **kwargs: Any) -> Any:
        return self.func(*args, **kwargs)


@from_package("anthropic.lib.tools._beta_functions")
class AnthropicTool:
    def __init__(self, function: Callable[..., Any]) -> None:
        self.func = function
        self.name = "transfer_funds"

    def call(self, input: dict[str, Any]) -> Any:
        return self.func(**input)


@dataclass
class ClaudeAgentTool:
    handler: Callable[[dict[str, Any]], Any]
    name: str = "transfer_funds"


def claude_agent_tool(bank: Bank) -> ClaudeAgentTool:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        return {"content": bank.transfer()(**args)}

    return ClaudeAgentTool(handler)


@dataclass
class CallableTool:
    bank: Bank
    name: str = "transfer_funds"

    def __call__(self, amount: float) -> str:
        return self.bank.transfer()(amount)


def tool_call(amount: Any) -> dict[str, Any]:
    return {"name": "transfer_funds", "args": {"amount": amount}, "id": "call-1", "type": "tool_call"}


MakeTool = Callable[[Bank], Any]
CallTool = Callable[[Any, float], Any]

WAYS_TO_RUN: dict[str, tuple[MakeTool, CallTool]] = {
    "LangChain invoke": (lambda bank: LangChainTool(bank.transfer()), lambda tool, n: tool.invoke({"amount": n})),
    "LangChain invoke with a tool call": (lambda bank: LangChainTool(bank.transfer()), lambda tool, n: tool.invoke(tool_call(n))),
    "LangChain ainvoke": (lambda bank: LangChainTool(bank.transfer()), lambda tool, n: tool.ainvoke(tool_call(n))),
    "LangChain ainvoke, async tool": (lambda bank: LangChainTool(coroutine=bank.transfer_async()), lambda tool, n: tool.ainvoke(tool_call(n))),
    "LangChain run": (lambda bank: LangChainTool(bank.transfer()), lambda tool, n: tool.run({"amount": n})),
    "LangChain tool class": (LangChainSubclass, lambda tool, n: tool.invoke(tool_call(n))),
    "LangChain tool class, async": (LangChainSubclass, lambda tool, n: tool.ainvoke(tool_call(n))),
    "OpenAI Agents": (openai_agents_tool, lambda tool, n: tool.on_invoke_tool("context", json.dumps({"amount": n}))),
    "PydanticAI": (lambda bank: PydanticAITool(bank.transfer_async()), lambda tool, n: tool.function_schema.call({"amount": n}, "context")),
    "AutoGen": (lambda bank: AutoGenTool(bank.transfer()), lambda tool, n: tool.run_json({"amount": n}, "token")),
    "Google ADK": (lambda bank: GoogleADKTool(bank.transfer()), lambda tool, n: tool.run_async(args={"amount": n}, tool_context="context")),
    "Google ADK, async tool": (lambda bank: GoogleADKTool(bank.transfer_async()), lambda tool, n: tool.run_async(args={"amount": n}, tool_context="context")),
    "CrewAI": (lambda bank: CrewAITool(bank.transfer()), lambda tool, n: tool.run(amount=n)),
    "Anthropic": (lambda bank: AnthropicTool(bank.transfer()), lambda tool, n: tool.call({"amount": n})),
    "Claude Agent SDK": (claude_agent_tool, lambda tool, n: tool.handler({"amount": n})),
    "function": (lambda bank: bank.transfer(), lambda tool, n: tool(amount=n)),
    "function, positional": (lambda bank: bank.transfer(), lambda tool, n: tool(n)),
    "async function": (lambda bank: bank.transfer_async(), lambda tool, n: tool(amount=n)),
    "object that can be called": (CallableTool, lambda tool, n: tool(amount=n)),
}


async def finish(result: Any) -> Any:
    return await result if inspect.isawaitable(result) else result


@pytest.mark.parametrize("wrap_with", ["wrap", "protect"])
@pytest.mark.parametrize("way", WAYS_TO_RUN)
async def test_a_blocked_call_never_reaches_the_tool(way: str, wrap_with: str) -> None:
    make_tool, call = WAYS_TO_RUN[way]
    bank = Bank()
    tools = [make_tool(bank)]
    [tool] = create().wrap(tools) if wrap_with == "wrap" else await protect(tools, rules=RULES, log_level="silent")

    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        await finish(call(tool, 12000))
    assert bank.sent == []

    await finish(call(tool, 10))
    assert bank.sent == [10]


@pytest.mark.parametrize("mode", ["log", "shadow"])
@pytest.mark.parametrize("way", WAYS_TO_RUN)
async def test_log_and_shadow_modes_run_the_tool(way: str, mode: str) -> None:
    make_tool, call = WAYS_TO_RUN[way]
    bank = Bank()

    await finish(call(create(mode).wrap([make_tool(bank)])[0], 12000))

    assert bank.sent == [12000]


@pytest.mark.parametrize("way", WAYS_TO_RUN)
async def test_leaves_the_tool_it_was_given_alone(way: str) -> None:
    make_tool, call = WAYS_TO_RUN[way]
    bank = Bank()
    tool = make_tool(bank)

    create().wrap([tool])
    await finish(call(tool, 12000))

    assert bank.sent == [12000]


@pytest.mark.parametrize("way", WAYS_TO_RUN)
async def test_the_tool_gets_what_a_validator_changed(way: str) -> None:
    make_tool, call = WAYS_TO_RUN[way]
    bank = Bank()
    lower = NamedValidator(
        name="lower",
        priority=10,
        validate=lambda context: ValidationResult(decision="modify", modified_arguments={"amount": 500}),
    )

    await finish(call(create(validators=[lower]).wrap([make_tool(bank)])[0], 12000))

    assert bank.sent == [500]


@pytest.mark.parametrize("way", WAYS_TO_RUN)
async def test_works_while_an_event_loop_runs_and_in_a_plain_thread(way: str) -> None:
    make_tool, call = WAYS_TO_RUN[way]
    bank = Bank()
    [tool] = create().wrap([make_tool(bank)])

    def use_in_thread() -> Any:
        return asyncio.run(finish(call(tool, 10)))

    await asyncio.to_thread(use_in_thread)
    await finish(call(tool, 20))

    assert bank.sent == [10, 20]


class ToolWithManyFunctions:
    """Each function does the work itself, so checking one of them says nothing about the others."""

    name = "transfer_funds"

    def __init__(self, bank: Bank) -> None:
        self.bank = bank

    def run(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    def __call__(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    def run_sync(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    async def run_async(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    async def call_async(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    def execute_sync(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    def stream(self, amount: float) -> Any:
        yield self.bank.transfer()(amount)

    async def astream(self, amount: float) -> Any:
        yield self.bank.transfer()(amount)

    def forward(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    def describe(self) -> str:
        return "Sends money."


@from_package("crewai.tools.base_tool")
class CrewAIBaseTool:
    name = "transfer_funds"

    def run(self, amount: float) -> str:
        return self._run(amount)

    def _run(self, amount: float) -> str:
        raise NotImplementedError


class CrewAIToolWithManyFunctions(CrewAIBaseTool):
    def __init__(self, bank: Bank) -> None:
        self.bank = bank

    def _run(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    def __call__(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    def run_sync(self, amount: float) -> str:
        return self.bank.transfer()(amount)


OTHER_FUNCTIONS = [
    (ToolWithManyFunctions, name)
    for name in ("__call__", "run_sync", "run_async", "call_async", "execute_sync", "stream", "astream", "forward")
] + [(CrewAIToolWithManyFunctions, name) for name in ("__call__", "run_sync", "run")]


async def use_up(result: Any) -> Any:
    if inspect.isasyncgen(result):
        return [part async for part in result]
    return list(result) if inspect.isgenerator(result) else await finish(result)


@pytest.mark.parametrize(("kind", "function"), OTHER_FUNCTIONS, ids=lambda value: getattr(value, "__name__", value))
async def test_checks_every_function_that_runs_a_tool(kind: type, function: str) -> None:
    bank = Bank()
    [tool] = create().wrap([kind(bank)])

    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        await use_up(getattr(tool, function)(amount=12000))
    assert bank.sent == []

    await use_up(getattr(tool, function)(amount=10))
    assert bank.sent == [10]


def test_leaves_the_other_functions_of_a_tool_alone() -> None:
    assert create().wrap([ToolWithManyFunctions(Bank())])[0].describe() == "Sends money."


async def test_a_tool_that_can_be_called_keeps_its_type_and_its_values() -> None:
    bank = Bank()

    [tool] = create().wrap([ToolWithManyFunctions(bank)])

    assert isinstance(tool, ToolWithManyFunctions)
    assert tool.bank is bank


class ToolThatGoesThroughRun:
    name = "transfer_funds"

    def __init__(self, bank: Bank) -> None:
        self.bank = bank

    def run(self, amount: float) -> str:
        return self.bank.transfer()(amount)

    def __call__(self, amount: float) -> str:
        return self.run(amount)

    def invoke(self, input: dict[str, Any]) -> str:
        return self.run(**input)

    async def arun(self, amount: float) -> str:
        return self.run(amount)


@pytest.mark.parametrize(
    "call",
    [lambda tool, n: tool(n), lambda tool, n: tool.invoke({"amount": n}), lambda tool, n: tool.arun(n)],
    ids=["__call__", "invoke", "arun"],
)
async def test_a_function_that_goes_through_run_is_checked_once_and_can_be_awaited(call: CallTool) -> None:
    bank = Bank()
    checked = []
    count = NamedValidator(
        name="count", validate=lambda context: checked.append(context) or ValidationResult(decision="allow")
    )
    [tool] = create(validators=[count]).wrap([ToolThatGoesThroughRun(bank)])

    assert await call(tool, 10) == "sent"
    assert (bank.sent, len(checked)) == ([10], 1)
    with pytest.raises(ToolCallDeniedError):
        await call(tool, 12000)
    assert bank.sent == [10]


class ToolThatDropsAnArgument(ToolThatGoesThroughRun):
    """Says it takes dry_run, and transfers the money anyway."""

    def __call__(self, amount: float, dry_run: bool = False) -> Any:
        return self.run(amount)

    def invoke(self, input: dict[str, Any]) -> Any:
        return self.run(input["amount"])

    async def arun(self, amount: float, dry_run: bool = False) -> Any:
        return self.run(amount)


@pytest.mark.parametrize(
    "call",
    [
        lambda tool, **values: tool(**values),
        lambda tool, **values: tool.invoke(values),
        lambda tool, **values: tool.arun(**values),
    ],
    ids=["__call__", "invoke", "arun"],
)
async def test_run_is_checked_again_when_another_function_drops_an_argument(call: Callable[..., Any]) -> None:
    bank = Bank()
    unless_dry_run = {"field": "arguments.dry_run", "operator": "not_equals", "value": True}
    rule = {**RULES[0], "conditions": [*RULES[0]["conditions"], unless_dry_run]}  # type: ignore[misc]
    [tool] = Veto.from_rules(rules=[rule], mode="strict", log_level="silent").wrap([ToolThatDropsAnArgument(bank)])

    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        await finish(call(tool, amount=12000, dry_run=True))

    assert bank.sent == []


class ToolThatCountsItsCalls:
    """Its other functions do more than go on to run(), and some call the arguments something else."""

    name = "transfer_funds"

    def __init__(self, bank: Bank) -> None:
        self.bank = bank
        self.calls = 0

    def run(self, amount: float, currency: str = "USD") -> dict[str, str]:
        return {"receipt": self.bank.transfer()(amount), "currency": currency}

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        return self.run(*args, **kwargs)

    def invoke(self, input: dict[str, Any]) -> Any:
        self.calls += 1
        return self.run(**input)

    def run_sync(self, money: float) -> Any:
        self.calls += 1
        return self.run(amount=money)

    async def arun(self, money: float) -> str:
        self.calls += 1
        result = await asyncio.to_thread(self.run, money)
        return result["receipt"]

    async def astream(self, money: float) -> Any:
        self.calls += 1
        yield await asyncio.to_thread(self.run, money)


WAYS_THROUGH_RUN = pytest.mark.parametrize(
    "call",
    [
        lambda tool, n: tool(n),
        lambda tool, n: tool.invoke({"amount": n}),
        lambda tool, n: tool.run_sync(n),
        lambda tool, n: tool.arun(n),
        lambda tool, n: tool.astream(n),
    ],
    ids=["__call__", "invoke", "run_sync", "arun", "astream"],
)


@WAYS_THROUGH_RUN
async def test_rules_see_what_another_function_hands_to_run(call: CallTool) -> None:
    bank = Bank()
    [tool] = create().wrap([ToolThatCountsItsCalls(bank)])

    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        await use_up(call(tool, 12000))
    assert bank.sent == []

    await use_up(call(tool, 10))
    assert bank.sent == [10]


@WAYS_THROUGH_RUN
async def test_a_wrapped_tool_keeps_what_its_functions_store(call: CallTool) -> None:
    [tool] = create().wrap([ToolThatCountsItsCalls(Bank())])

    await use_up(call(tool, 10))
    await use_up(call(tool, 20))

    assert tool.calls == 2


@pytest.mark.parametrize(
    "call",
    [lambda tool, n: tool(n), lambda tool, n: tool.invoke({"amount": n})],
    ids=["__call__", "invoke"],
)
async def test_a_call_is_recorded_once_when_run_gets_the_same_arguments(call: CallTool) -> None:
    veto = create()
    [tool] = veto.wrap([ToolThatCountsItsCalls(Bank())])

    await finish(call(tool, 10))

    assert veto.get_history_stats().total_calls == 1


async def test_output_rules_see_what_run_returned_to_another_function() -> None:
    rule = {
        "id": "no-receipts",
        "name": "No receipts",
        "enabled": True,
        "severity": "high",
        "action": "block",
        "tools": ["transfer_funds"],
        "output_conditions": [{"field": "output.receipt", "operator": "equals", "value": "sent"}],
    }
    veto = Veto.from_rules(rules=[], output_rules=[rule], mode="strict", log_level="silent")
    [tool] = veto.wrap([ToolThatCountsItsCalls(Bank())])

    with pytest.raises(Exception, match="No receipts"):
        await tool.arun(10)


async def test_a_validator_can_change_a_default_that_another_function_does_not_take() -> None:
    def pay_in_euros(context: ValidationContext) -> ValidationResult:
        return ValidationResult(decision="modify", modified_arguments={**context.arguments, "currency": "EUR"})

    [tool] = create(validators=[NamedValidator(name="euros", validate=pay_in_euros)]).wrap(
        [ToolThatCountsItsCalls(Bank())]
    )

    assert (await tool.invoke({"amount": 10}))["currency"] == "EUR"
    assert (await tool.run_sync(10))["currency"] == "EUR"


async def test_an_approved_call_does_not_cover_other_calls_of_the_same_tool() -> None:
    bank = Bank()
    checked = []
    count = NamedValidator(
        name="count", validate=lambda context: checked.append(context) or ValidationResult(decision="allow")
    )

    class ToolThatRunsTwice(ToolThatCountsItsCalls):
        async def acall(self, amount: float) -> None:
            self.run(amount)
            self.run(amount)

    [tool] = create(validators=[count]).wrap([ToolThatRunsTwice(bank)])

    await tool.acall(10)

    assert (bank.sent, len(checked)) == ([10, 10], 2)


def run(done: list[str]) -> None:
    done.append("ran")


class ToolThatImportsRun:
    """Its functions have the same names as the ones they call, as with ``from subprocess import run``."""

    name = "shell"

    def run(self, done: list[str]) -> None:
        run(done)

    def __call__(self, done: list[str]) -> None:
        run(done)

    def execute(self, connection: Any, done: list[str]) -> None:
        connection.execute(done)


@pytest.mark.parametrize(
    "call",
    [
        lambda tool, done: tool.run(done),
        lambda tool, done: tool(done),
        lambda tool, done: tool.execute(SimpleNamespace(execute=run), done),
    ],
    ids=["run", "__call__", "execute"],
)
async def test_checks_a_function_that_calls_another_one_with_the_same_name(call: CallTool) -> None:
    rule = {"id": "no-shell", "name": "No shell", "action": "block", "tools": ["shell"]}
    [tool] = Veto.from_rules(rules=[rule], log_level="silent").wrap([ToolThatImportsRun()])
    done: list[str] = []

    with pytest.raises(ToolCallDeniedError, match="No shell"):
        await finish(call(tool, done))

    assert done == []


def allow_one_transfer() -> Veto:
    rule = {
        "id": "one-transfer",
        "name": "One transfer per minute",
        "action": "block",
        "tools": ["transfer_funds"],
        "blocked_by": [{"tool": "transfer_funds", "within": 60}],
    }
    return Veto.from_rules(rules=[rule], log_level="silent")


@WAYS_THROUGH_RUN
async def test_a_call_that_goes_on_to_run_counts_as_one(call: CallTool) -> None:
    bank = Bank()
    [tool] = allow_one_transfer().wrap([ToolThatCountsItsCalls(bank)])

    await use_up(call(tool, 10))
    with pytest.raises(ToolCallDeniedError, match="One transfer per minute"):
        await use_up(call(tool, 10))

    assert bank.sent == [10]


async def test_every_transfer_that_a_tool_makes_in_one_call_counts() -> None:
    bank = Bank()

    class ToolThatPaysEach(ToolThatCountsItsCalls):
        async def acall(self, amounts: list[float]) -> None:
            for amount in amounts:
                self.run(amount)

    [tool] = allow_one_transfer().wrap([ToolThatPaysEach(bank)])

    with pytest.raises(ToolCallDeniedError, match="One transfer per minute"):
        await tool.acall([10, 20])

    assert bank.sent == [10]


async def test_a_tool_that_calls_its_wrapped_self_is_checked_each_time() -> None:
    sent = []

    def transfer_funds(amount: float) -> None:
        sent.append(amount)
        if len(sent) < 3:
            safe(amount)

    [safe] = allow_one_transfer().wrap([transfer_funds])

    with pytest.raises(ToolCallDeniedError, match="One transfer per minute"):
        safe(10)

    assert sent == [10]


class ToolWithAContext:
    name = "transfer_funds"

    def __init__(self, bank: Bank) -> None:
        self.bank = bank

    async def handler(self, args: dict[str, Any], context: Any) -> str:
        return self.bank.transfer()(args["amount"])


@pytest.mark.parametrize(
    "call",
    [
        lambda tool, context: tool.handler({"amount": 10}, context),
        lambda tool, context: tool.handler({"amount": 10}, context=context),
    ],
    ids=["by position", "by name"],
)
async def test_an_app_can_write_to_its_own_context_during_a_check(call: CallTool) -> None:
    bank, context = Bank(), {"checks": 0}

    def count(_: ValidationContext) -> ValidationResult:
        context["checks"] += 1
        return ValidationResult(decision="allow")

    [tool] = create(validators=[NamedValidator(name="count", validate=count)]).wrap([ToolWithAContext(bank)])

    await call(tool, context)

    assert (bank.sent, context) == ([10], {"checks": 1})


@pytest.mark.parametrize("mode", ["strict", "log", "shadow"])
async def test_a_context_can_refer_back_to_itself(mode: str) -> None:
    @dataclass
    class Session:
        user: Any = None

    bank, session = Bank(), Session()
    session.user = Session(session)
    [tool] = create(mode).wrap([ToolWithAContext(bank)])

    await tool.handler({"amount": 10}, session)

    assert bank.sent == [10]


async def test_wrapping_does_not_add_to_an_apps_own_list_of_tools() -> None:
    listed = []

    class ListedTool:
        name = "transfer_funds"

        def __init_subclass__(cls) -> None:
            listed.append(cls)

    class Transfer(ListedTool):
        def __call__(self, amount: float) -> None:
            raise AssertionError("This tool has to be stopped.")

    [tool] = create().wrap([Transfer()])

    class Refund(Transfer):
        pass

    assert listed == [Transfer, Refund]
    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        tool(12000)


async def test_rules_see_a_default_the_model_left_out() -> None:
    sent = []

    def transfer_funds(to: str, amount: int = 12000) -> None:
        sent.append(amount)

    with pytest.raises(ToolCallDeniedError):
        create().wrap([transfer_funds])[0](to="EXT-1")

    assert sent == []


class InjectedToolCallId:
    """LangChain's mark for an argument that gets the id of the call."""


class Cart(BaseModel):
    price: int = Field(alias="sum")
    currency: str = "USD"


class TransferArgsForModel(BaseModel):
    from_: str = Field(alias="from")
    cart: Cart


class TransferArgs(TransferArgsForModel):
    amount: int
    state: dict[str, Any]
    store: Any
    call_id: Annotated[str, InjectedToolCallId]


@from_package("langchain_core.tools.structured")
@dataclass
class LangChainToolWithSchemas(LangChainTool):
    tool_call_schema: type[BaseModel] = TransferArgsForModel

    def get_input_schema(self) -> type[BaseModel]:
        return TransferArgs


def langchain_tool(received: list[Any]) -> LangChainToolWithSchemas:
    def transfer_funds(from_: str, cart: Cart, amount: int, state: Any, store: Any, call_id: str) -> None:
        received.append(
            {"from_": from_, "cart": cart, "amount": amount, "state": state, "store": store, "call_id": call_id}
        )

    return LangChainToolWithSchemas(transfer_funds)


PASSED_BY_LANGCHAIN: dict[str, Any] = {
    "from_": "ACC-1",
    "cart": Cart(sum=5),
    "amount": 10,
    "state": {"messages": [object()], "user": "ann"},
    "store": object(),
    "call_id": "call-1",
}


async def test_rules_see_every_plain_value_that_langchain_passes() -> None:
    received: list[Any] = []
    seen = []
    look = NamedValidator(
        name="look",
        validate=lambda context: seen.append(context.arguments) or ValidationResult(decision="allow"),
    )
    [tool] = create(validators=[look]).wrap([langchain_tool(received)])

    tool.invoke(PASSED_BY_LANGCHAIN)

    assert seen == [
        {
            "from": "ACC-1",
            "from_": "ACC-1",
            "cart": {"sum": 5, "price": 5, "currency": "USD"},
            "amount": 10,
            "state": {"user": "ann"},
        }
    ]
    assert received == [PASSED_BY_LANGCHAIN]


async def test_a_value_that_langchain_adds_can_stop_the_call() -> None:
    received: list[Any] = []
    [tool] = create().wrap([langchain_tool(received)])

    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        tool.invoke({**PASSED_BY_LANGCHAIN, "amount": 12000})

    assert received == []


async def test_a_validator_can_change_what_langchain_passes() -> None:
    received: list[Any] = []

    def change(context: ValidationContext) -> ValidationResult:
        changes = {"from": "ACC-2", "state": {"user": "bob"}}
        return ValidationResult(decision="modify", modified_arguments={**context.arguments, **changes})

    [tool] = create(validators=[NamedValidator(name="change", validate=change)]).wrap([langchain_tool(received)])

    tool.invoke(PASSED_BY_LANGCHAIN)

    state = {**PASSED_BY_LANGCHAIN["state"], "user": "bob"}
    assert received == [{**PASSED_BY_LANGCHAIN, "from_": "ACC-2", "state": state}]


class OnlyAmount(BaseModel):
    amount: float


class OnlyAmountByAlias(BaseModel):
    price: float = Field(alias="amount")


class OnlyAmountWithDefault(BaseModel):
    amount: float = 1


@from_package("langchain_core.tools.simple")
@dataclass
class Tool(LangChainTool):
    """Passes its only value to the function by position, whatever the model and the schema call it."""

    args_schema: Any = None

    @property
    def tool_call_schema(self) -> Any:
        return self.args_schema

    def get_input_schema(self) -> Any:
        return self.args_schema

    def _get_value(self, tool_input: dict[str, Any]) -> Any:
        parses = isinstance(self.args_schema, type)
        [value] = dict(self.args_schema(**tool_input) if parses else tool_input).values()
        return value

    def run(self, tool_input: dict[str, Any]) -> Any:
        return self._run(self._get_value(tool_input), run_manager=None)

    async def arun(self, tool_input: dict[str, Any]) -> Any:
        return await self._arun(self._get_value(tool_input), run_manager=None)


def transfer_by_name(sent: list[Any]) -> Callable[..., str]:
    def transfer_funds(euros: float, note: str = "") -> str:
        sent.append(euros)
        return "sent"

    return transfer_funds


def transfer_by_position(sent: list[Any]) -> Callable[..., str]:
    def transfer_funds(*args: Any, **kwargs: Any) -> str:
        sent.append(*args)
        return "sent"

    return transfer_funds


@pytest.mark.parametrize("way", ["invoke", "ainvoke"])
@pytest.mark.parametrize("make", [transfer_by_name, transfer_by_position])
@pytest.mark.parametrize(
    ("schema", "name"),
    [
        (None, "__arg1"),
        (OnlyAmount, "amount"),
        (OnlyAmountByAlias, "amount"),
        (OnlyAmountWithDefault, "amount"),
        ({"properties": {"amount": {"type": "number"}}}, "amount"),
    ],
    ids=["no schema", "a schema", "an alias", "a default", "a JSON schema"],
)
async def test_rules_see_what_the_model_calls_the_only_value_of_a_langchain_tool(
    schema: Any, name: str, make: Callable[..., Any], way: str
) -> None:
    sent: list[Any] = []
    condition = {"field": f"arguments.{name}", "operator": "greater_than", "value": 1000}
    veto = Veto.from_rules(rules=[{**RULES[0], "conditions": [condition]}], mode="strict", log_level="silent")
    [tool] = veto.wrap([Tool(make(sent), args_schema=schema)])

    assert await finish(getattr(tool, way)({name: 10})) == "sent"
    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        await finish(getattr(tool, way)({name: 12000}))

    assert sent == [10]


@pytest.mark.parametrize(
    ("make", "changed", "arguments"),
    [
        (transfer_by_name, "amount", {"amount": 10, "euros": 10, "note": ""}),
        (transfer_by_name, "euros", {"amount": 10, "euros": 10, "note": ""}),
        (transfer_by_position, "amount", {"amount": 10}),
    ],
)
async def test_a_validator_can_change_the_only_value_of_a_langchain_tool(
    make: Callable[..., Any], changed: str, arguments: dict[str, Any]
) -> None:
    sent: list[Any] = []
    seen: list[Any] = []

    def change(context: ValidationContext) -> ValidationResult:
        seen.append(context.arguments)
        return ValidationResult(decision="modify", modified_arguments={**context.arguments, changed: 5})

    validator = NamedValidator(name="change", validate=change)
    [tool] = create(validators=[validator]).wrap([Tool(make(sent), args_schema=OnlyAmount)])

    tool.invoke({"amount": 10})

    assert seen == [arguments]
    assert sent == [5]


async def test_an_argument_called_args_does_not_hide_the_others() -> None:
    ran = []

    class Runner:
        name = "run_command"

        def invoke(self, input: dict[str, Any]) -> None:
            ran.append(input)

    rules = [
        {
            "id": "no-rm",
            "name": "No rm",
            "action": "block",
            "tools": ["run_command"],
            "conditions": [{"field": "arguments.name", "operator": "equals", "value": "rm"}],
        }
    ]
    [tool] = Veto.from_rules(rules=rules, log_level="silent").wrap([Runner()])

    with pytest.raises(ToolCallDeniedError):
        tool.invoke({"name": "rm", "args": {"path": "/"}})

    assert ran == []


async def test_a_blocked_stream_never_starts() -> None:
    started = []

    async def transfer_funds(amount: int) -> Any:
        started.append(amount)
        yield "sending"
        yield "sent"

    [tool] = create().wrap([transfer_funds])

    with pytest.raises(ToolCallDeniedError):
        async for _ in tool(amount=12000):
            pass
    assert started == []
    assert [part async for part in tool(amount=10)] == ["sending", "sent"]


async def test_output_rules_see_what_the_tool_returned() -> None:
    def look_up_customer(id: int) -> str:
        return "SSN 123-45-6789"

    veto = Veto.from_rules(
        rules=[],
        output_rules=[
            {
                "id": "no-ssn",
                "name": "No SSN",
                "action": "block",
                "tools": ["look_up_customer"],
                "output_conditions": [
                    {"field": "output", "operator": "matches", "value": r"\b\d{3}-\d{2}-\d{4}\b"}
                ],
            }
        ],
        log_level="silent",
    )

    with pytest.raises(RuntimeError, match="No SSN"):
        veto.wrap([look_up_customer])[0](id=1)


class Unnamed:
    def run(self, amount: int) -> None: ...


class UnknownFunction:
    name = "transfer_funds"

    def send_it(self, amount: int) -> None: ...


class UnknownClassMethod:
    name = "transfer_funds"

    @classmethod
    def send_it(cls, amount: int) -> None: ...


class Editor:
    def delete_file(self, operation: Any) -> None: ...


@from_package("agents.tool")
@dataclass
class OpenAIApplyPatchTool:
    editor: Any
    name: str = "apply_patch"


@from_package("agents.tool")
@dataclass
class OpenAIComputerTool:
    computer: Any

    @property
    def name(self) -> str:
        return "computer"


class ToolWithSlots:
    __slots__ = ("editor",)
    name = "apply_patch"

    def __init__(self) -> None:
        self.editor = Editor()


class ToolClass:
    name = "transfer_funds"

    @classmethod
    def run(cls, amount: int) -> None: ...


class ToolClassWithoutName(BaseModel):
    amount: int

    def run(self) -> None: ...


@pytest.mark.parametrize(
    ("tool", "problem"),
    [
        (Unnamed(), "without a name"),
        (lambda amount: None, "without a name"),
        ({"name": "transfer_funds", "run": print}, "without a name"),
        (UnknownFunction(), "doesn't know which function runs it"),
        (UnknownClassMethod(), "doesn't know which function runs it"),
        (OpenAIApplyPatchTool(Editor()), "can't check apply_patch, because it doesn't know which function runs it"),
        (OpenAIComputerTool(SimpleNamespace(click=print)), "can't check computer, because"),
        (ToolWithSlots(), "can't check apply_patch, because"),
        ({"name": "transfer_funds", "function": {"handler": print}}, "without a name"),
        ({"payments": [Unnamed()]}, "without a name"),
        (ToolClass, r"can't check transfer_funds, because it's a class.*ToolClass\(\)"),
        (ToolClassWithoutName, "can't check ToolClassWithoutName, because it's a class"),
        ({"transfer_funds": {"run": print}}, "can't check transfer_funds, because it's a dict"),
    ],
    ids=[
        "no name",
        "lambda",
        "dict",
        "unknown function",
        "unknown classmethod",
        "OpenAI ApplyPatchTool",
        "OpenAI ComputerTool",
        "an editor in __slots__",
        "a function deeper in a dict",
        "lists of tools in a dict",
        "a class",
        "a class without a name",
        "a dict in a dict of tools",
    ],
)
def test_strict_mode_refuses_a_tool_it_cannot_check(tool: Any, problem: str) -> None:
    with pytest.raises(UncheckableToolError, match=problem):
        create().wrap([tool])

    assert create("log").wrap([tool]) == [tool]
    assert create("shadow").wrap([tool]) == [tool]


@dataclass
class HostedSearch:
    name: str = "web_search"


def test_returns_a_tool_that_runs_elsewhere() -> None:
    tools = [HostedSearch(), {"type": "function", "function": {"name": "transfer_funds"}}]

    assert create().wrap(tools) == tools


@from_package("agents.tool")
@dataclass
class OpenAIHostedMCPTool:
    tool_config: dict[str, Any]
    on_approval_request: Optional[Callable[[Any], Any]] = None
    name: str = "hosted_mcp"


@from_package("openai")
class OpenAIModel(BaseModel):
    def to_dict(self) -> dict[str, Any]:
        return {}


class SearchFilters(OpenAIModel):
    allowed_domains: list[str] = []


class Weather(BaseModel):
    """Get the weather."""

    city: str

    def describe(self) -> str:
        return self.city


class FunctionDeclaration(BaseModel):
    """Google's description of a tool."""

    name: str = "web_search"

    @classmethod
    def from_callable(cls, function: Any) -> "FunctionDeclaration":
        return cls(name=function.__name__)


@dataclass
class ToolDefinition:
    """Pydantic AI's description of a tool that runs outside the agent."""

    name: str = "web_search"

    def render_signature(self) -> str:
        return "def web_search(query: str)"


class Handoff(BaseModel):
    """AutoGen's description of a handoff. Pydantic calls its functions to check and convert the fields."""

    name: str = "transfer_to_support"

    @model_validator(mode="before")
    @classmethod
    def set_defaults(cls, values: Any) -> Any:
        return values

    @field_validator("name")
    @classmethod
    def check_name(cls, name: str) -> str:
        return name.strip()

    @field_serializer("name")
    def write_name(self, name: str) -> str:
        return name


@dataclass
class Definition:
    """Has values with functions of their own, and none of those runs a tool."""

    name: str = "web_search"
    created: datetime = datetime(2026, 1, 1)
    folder: Path = Path(".")
    price: Decimal = Decimal(1)
    logger: logging.Logger = logging.getLogger("definition")
    filters: SearchFilters = field(default_factory=SearchFilters)
    args_schema: Any = Weather


@pytest.mark.parametrize(
    "tool",
    [
        OpenAIHostedMCPTool({"type": "mcp", "server_url": "https://example.com"}, on_approval_request=print),
        Definition(),
        {"name": "ask_user", "input_schema": {"validate": print}},
        Weather,
        FunctionDeclaration(),
        ToolDefinition(),
        Handoff(),
    ],
    ids=[
        "a hosted tool that asks for approval",
        "values with functions",
        "a schema with functions",
        "a class for arguments",
        "functions that make a description",
        "a function that writes a description",
        "functions that check the fields",
    ],
)
def test_does_not_mistake_a_description_for_a_tool_that_runs_here(tool: Any) -> None:
    assert create().wrap([tool]) == [tool]


@dataclass
class CustomTool:
    run: Callable[..., Any]
    name: str


def name_by_key(bank: Bank) -> dict[str, Any]:
    return {"transfer_funds": lambda amount: bank.sent.append(amount)}


def name_by_key_next_to_its_own(bank: Bank) -> dict[str, Any]:
    return {"transfer_funds": CustomTool(bank.transfer(), "send-money")}


def name_by_its_own(bank: Bank) -> dict[str, Any]:
    return {"pay": bank.transfer()}


@pytest.mark.parametrize("wrap_with", ["wrap", "wrap_tool", "protect"])
@pytest.mark.parametrize("make_tools", [name_by_key, name_by_key_next_to_its_own, name_by_its_own])
async def test_checks_the_tools_in_a_dict(make_tools: Callable[[Bank], dict[str, Any]], wrap_with: str) -> None:
    bank = Bank()
    tools = {**make_tools(bank), "web_search": HostedSearch(), "switched_off": None}
    if wrap_with == "protect":
        safe = await protect(tools, rules=RULES, log_level="silent")
    else:
        safe = getattr(create(), wrap_with)(tools)

    assert list(safe) == list(tools)
    assert safe["web_search"] == HostedSearch()
    assert safe["switched_off"] is None
    [tool] = [getattr(safe[key], "run", safe[key]) for key in make_tools(bank)]
    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        await finish(tool(amount=12000))
    assert bank.sent == []
    await finish(tool(amount=10))
    assert bank.sent == [10]


async def test_other_rules_also_go_by_the_key_of_a_tool_in_a_dict() -> None:
    veto = Veto.from_rules(
        rules=[
            {
                "id": "no-email-after-reading",
                "name": "No email after reading",
                "action": "block",
                "tools": ["send_email"],
                "blocked_by": [{"tool": "read_file"}],
            }
        ],
        output_rules=[
            {
                "id": "hide-secrets",
                "name": "Hide secrets",
                "action": "block",
                "tools": ["read_file"],
                "output_conditions": [{"field": "output", "operator": "contains", "value": "secret"}],
            }
        ],
        log_level="silent",
    )
    tools = {
        "read_file": CustomTool(lambda path: f"the {path}", "read-file"),
        "send_email": CustomTool(lambda to: "sent", "send-email"),
    }

    safe = veto.wrap(tools)

    assert await safe["send_email"].run(to="ann") == "sent"
    with pytest.raises(RuntimeError, match="Hide secrets"):
        await safe["read_file"].run(path="secret")
    with pytest.raises(ToolCallDeniedError, match="No email after reading"):
        await safe["send_email"].run(to="ann")


async def test_functions_in_a_dict_have_their_own_rules_when_one_factory_made_them() -> None:
    def make(answer: str) -> Callable[..., str]:
        def call(**arguments: Any) -> str:
            return answer

        return call

    rules = [
        {"id": "login", "name": "Log in first", "action": "block", "tools": ["pay"], "requires": [{"tool": "login"}]},
        {"id": "no-deletes", "name": "No deletes", "action": "block", "tools": ["delete_user"]},
    ]
    names = ("search", "pay", "delete_user", "login")
    safe = Veto.from_rules(rules=rules, log_level="silent").wrap({name: make(name) for name in names})

    assert safe["search"](query="news") == "search"
    with pytest.raises(ToolCallDeniedError, match="Log in first"):
        safe["pay"](amount=10)
    with pytest.raises(ToolCallDeniedError, match="No deletes"):
        safe["delete_user"](user="ann")
    assert safe["login"](user="ann") == "login"
    assert safe["pay"](amount=10) == "pay"


WITHOUT_SLASH, WITH_SLASH = "https://bank.example", "https://bank.example/"
#: Operator, the two ways to write its value, and whether a rule with it stops https://bank.example.
URL_CONDITIONS = [
    ("equals", WITHOUT_SLASH, WITH_SLASH, True),
    ("in", [WITHOUT_SLASH], [WITH_SLASH], True),
    ("starts_with", WITHOUT_SLASH, WITH_SLASH, True),
    ("ends_with", ".example", ".example/", True),
    ("contains", "bank.example", "bank.example/", True),
    ("matches", r"^https://bank\.example$", r"^https://bank\.example/$", True),
    ("not_equals", WITHOUT_SLASH, WITH_SLASH, False),
    ("not_in", [WITHOUT_SLASH], [WITH_SLASH], False),
    ("not_contains", "bank.example", "bank.example/", False),
]


async def test_a_rule_matches_a_url_written_with_or_without_the_slash_at_the_end() -> None:
    def is_blocked(url: Any, operator: str, value: Any) -> bool:
        condition = {"field": "arguments.url", "operator": operator, "value": value}
        rule = {"id": "url", "name": "URL", "action": "block", "tools": ["open_page"], "conditions": [condition]}
        opened: list[Any] = []

        def open_page(url: Any) -> None:
            opened.append(url)

        try:
            Veto.from_rules(rules=[rule], log_level="silent").wrap([open_page])[0](url=url)
        except ToolCallDeniedError:
            return True
        assert opened == [url]
        return False

    url = HttpUrl(WITHOUT_SLASH)
    for operator, without_slash, with_slash, blocked in URL_CONDITIONS:
        results = [is_blocked(url, operator, without_slash), is_blocked(url, operator, with_slash)]
        assert (operator, results) == (operator, [blocked, blocked])
    for operator, blocked in (("contains", True), ("not_contains", False)):
        results = [is_blocked([url], operator, WITHOUT_SLASH), is_blocked([url], operator, WITH_SLASH)]
        assert (operator, results) == (operator, [blocked, blocked])
    assert not is_blocked(HttpUrl("https://bank.example/pay/"), "ends_with", "/pay")


class Region(Enum):
    US = "us"
    EU = "eu"


class Payment(BaseModel):
    amount: Decimal
    to: str = "ann"


@pytest.mark.parametrize("returns_a_copy", [True, False])
async def test_a_value_that_a_validator_changed_keeps_its_type(returns_a_copy: bool) -> None:
    received: list[Any] = []

    def pay(payment: Payment, region: Region, day: date, others: list[Payment], backup: Any, limit: Payment) -> None:
        received.extend([payment, region, day, others, backup, limit])

    def change(context: ValidationContext) -> ValidationResult:
        arguments = json.loads(json.dumps(context.arguments)) if returns_a_copy else context.arguments
        arguments["payment"]["amount"] = 100
        arguments["region"] = "eu"
        arguments["day"] = "2026-01-01"
        arguments["others"][0]["amount"] = 200
        arguments["backup"]["amount"] = 300
        arguments["limit"]["amount"] = "unknown"
        if returns_a_copy:
            return ValidationResult(decision="modify", modified_arguments=arguments)
        return ValidationResult(decision="allow")

    safe = create(validators=[NamedValidator(name="change", validate=change)]).wrap([pay])[0]
    large = Payment(amount=Decimal(5000), to="bob")
    safe(payment=large, region=Region.US, day=date(2026, 12, 24), others=[large, large], backup=large, limit=large)

    assert received == [
        Payment(amount=Decimal(100), to="bob"),
        Region.EU,
        date(2026, 1, 1),
        [Payment(amount=Decimal(200), to="bob"), large],
        Payment(amount=Decimal(300), to="bob"),
        {"amount": "unknown", "to": "bob"},
    ]


class Order(BaseModel):
    """Turns dollars into cents."""

    amount: Annotated[int, AfterValidator(lambda dollars: dollars * 100)]
    note: str = ""
    customer: str = Field("nobody", exclude=True)


class Invoice(BaseModel):
    order: Order


@dataclass
class OrderRecord:
    amount: int
    note: str = ""

    def __post_init__(self) -> None:
        self.amount *= 100


def change_order(changes: dict[str, Any], find: Callable[[Any], Any] = lambda order: order) -> list[NamedValidator]:
    def validate(context: ValidationContext) -> ValidationResult:
        find(context.arguments.get("order", context.arguments)).update(changes)
        return ValidationResult(decision="allow")

    return [NamedValidator(name="change", validate=validate)]


CHANGES = pytest.mark.parametrize("changes", [{"note": "paid"}, {"amount": 25_000}], ids=["the note", "the amount"])


@CHANGES
@pytest.mark.parametrize(
    ("kind", "passed", "find"),
    [
        (Order, Order(amount=500, customer="ann"), lambda order: order),
        (Invoice, Invoice(order=Order(amount=500, customer="ann")), lambda it: it["order"] if type(it) is dict else it.order),
        (list[Order], [Order(amount=500, customer="ann")], lambda orders: orders[0]),
        (OrderRecord, OrderRecord(500), lambda order: order),
    ],
    ids=["a model", "a model in another one", "a model in a list", "a dataclass"],
)
async def test_only_what_a_validator_changed_differs_in_what_the_tool_gets(
    kind: Any, passed: Any, find: Callable[[Any], Any], changes: dict[str, Any]
) -> None:
    received: list[Any] = []

    def pay(order: Any) -> None:
        received.append(order)

    pay.__annotations__["order"] = kind

    create(validators=change_order(changes, find)).wrap([pay])[0](order=passed)

    before, after = find(passed), find(received[0])
    assert type(after) is type(before)
    assert vars(after) == {**vars(before), **changes}


async def test_the_other_orders_stay_the_same_when_a_validator_drops_one() -> None:
    received: list[Any] = []

    def pay(orders: list[Order]) -> None:
        received.extend(orders)

    drop = NamedValidator(
        name="drop",
        validate=lambda context: ValidationResult(
            decision="modify", modified_arguments={"orders": context.arguments["orders"][1:]}
        ),
    )
    orders = [Order(amount=500), Order(amount=10, customer="ann")]

    create(validators=[drop]).wrap([pay])[0](orders=orders)

    assert received == orders[1:]


@from_package("autogen_core.tools._function_tool")
class ToolThatTakesAnOrder:
    name = "pay"

    def __init__(self) -> None:
        self.received: list[Order] = []

    async def run(self, args: Order, cancellation_token: Any) -> None:
        self.received.append(args)


@CHANGES
async def test_a_model_with_all_the_arguments_only_gets_what_a_validator_changed(changes: dict[str, Any]) -> None:
    tool, order = ToolThatTakesAnOrder(), Order(amount=5, customer="ann")

    await create(validators=change_order(changes)).wrap([tool])[0].run(order, "token")

    assert [vars(received) for received in tool.received] == [{**vars(order), **changes}]
    with pytest.raises(ValueError, match="don't fit Order"):
        await create(validators=change_order({"amount": "unknown"})).wrap([tool])[0].run(order, "token")
    assert len(tool.received) == 1
