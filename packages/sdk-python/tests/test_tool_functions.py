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
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, Optional

import pytest

from veto import ToolCallDeniedError, Veto, protect
from veto.core.tool_functions import UncheckableToolError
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


async def test_rules_see_a_default_the_model_left_out() -> None:
    sent = []

    def transfer_funds(to: str, amount: int = 12000) -> None:
        sent.append(amount)

    with pytest.raises(ToolCallDeniedError):
        create().wrap([transfer_funds])[0](to="EXT-1")

    assert sent == []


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


@pytest.mark.parametrize(
    ("tool", "problem"),
    [
        (Unnamed(), "without a name"),
        (lambda amount: None, "without a name"),
        ({"name": "transfer_funds", "run": print}, "without a name"),
        (UnknownFunction(), "doesn't know which function runs it"),
    ],
    ids=["no name", "lambda", "dict", "unknown function"],
)
def test_strict_mode_refuses_a_tool_it_cannot_check(tool: Any, problem: str) -> None:
    with pytest.raises(UncheckableToolError, match=problem):
        create().wrap([tool])

    assert create("log").wrap([tool]) == [tool]
    assert create("shadow").wrap([tool]) == [tool]


def test_returns_a_tool_that_runs_elsewhere() -> None:
    @dataclass
    class HostedSearch:
        name: str = "web_search"

    tools = [HostedSearch(), {"type": "function", "function": {"name": "transfer_funds"}}]

    assert create().wrap(tools) == tools
