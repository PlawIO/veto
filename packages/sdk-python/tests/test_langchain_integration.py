"""The LangChain middleware and the LangGraph node, with stand-ins for what those packages pass them."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any, Optional

import pytest
from pydantic import BaseModel, ConfigDict, Field

from veto import ToolCallDeniedError, Veto
from veto.integrations.langchain import VetoMiddleware, create_veto_tool_node, veto_wrap_tool_call
from veto.types.config import NamedValidator, ValidationContext, ValidationResult


def rule(action: str) -> dict[str, Any]:
    return {
        "id": "limit-transfers",
        "name": "Limit transfers",
        "action": action,
        "tools": ["transfer_funds"],
        "conditions": [{"field": "arguments.amount", "operator": "greater_than", "value": 1000}],
    }


LOWER_AMOUNT = NamedValidator(
    name="lower",
    priority=10,
    validate=lambda context: ValidationResult(decision="modify", modified_arguments={"amount": 500}),
)


def create(action: str = "block", mode: str = "strict", **options: Any) -> Veto:
    return Veto.from_rules(rules=[rule(action)], mode=mode, log_level="silent", **options)  # type: ignore[arg-type]


def call(amount: int, id: str = "call-1") -> dict[str, Any]:
    return {"name": "transfer_funds", "args": {"amount": amount}, "id": id, "type": "tool_call"}


def content(message: Any) -> str:
    return message["content"] if isinstance(message, dict) else message.content


@dataclass
class Request:
    """LangChain's ToolCallRequest."""

    tool_call: dict[str, Any]
    tool: Any = None

    def override(self, **changes: Any) -> "Request":
        return replace(self, **changes)


@pytest.mark.parametrize("action", ["block", "require_approval"])
@pytest.mark.parametrize("make", [VetoMiddleware, veto_wrap_tool_call])
async def test_middleware_stops_a_call(make: Callable[[Veto], VetoMiddleware], action: str) -> None:
    middleware = make(create(action))
    ran: list[int] = []

    def handler(request: Request) -> str:
        ran.append(request.tool_call["args"]["amount"])
        return "sent"

    async def async_handler(request: Request) -> str:
        return handler(request)

    refused = middleware.wrap_tool_call(Request(call(12000)), handler)
    refused_async = await middleware.awrap_tool_call(Request(call(12000)), async_handler)
    assert "Limit transfers" in content(refused)
    assert "Limit transfers" in content(refused_async)
    assert ran == []

    assert middleware.wrap_tool_call(Request(call(10)), handler) == "sent"
    assert await middleware.awrap_tool_call(Request(call(20)), async_handler) == "sent"
    assert ran == [10, 20]


async def test_middleware_passes_on_what_a_validator_changed() -> None:
    middleware = VetoMiddleware(create(validators=[LOWER_AMOUNT]))

    received = middleware.wrap_tool_call(Request(call(12000)), lambda request: request.tool_call["args"])

    assert received == {"amount": 500}


async def test_middleware_can_raise() -> None:
    middleware = VetoMiddleware(create(), throw_on_deny=True)

    with pytest.raises(ToolCallDeniedError):
        middleware.wrap_tool_call(Request(call(12000)), lambda request: "sent")


class Payment(BaseModel):
    currency: str
    amount: int = Field(12000, alias="sum")


class TransferArgs(BaseModel):
    from_: str = Field(alias="from")
    amount: int = 12000
    note: Optional[str] = None
    payments: list[Payment] = []


class TransferArgsWithAlias(BaseModel):
    amount: int = Field(12000, alias="sum")


class TransferArgsWithBothNames(TransferArgsWithAlias):
    model_config = ConfigDict(populate_by_name=True)


@dataclass
class TransferTool:
    """LangChain fills in the defaults of such a tool right before it runs."""

    args_schema: type[BaseModel] = TransferArgs
    name: str = "transfer_funds"

    @property
    def tool_call_schema(self) -> type[BaseModel]:
        return self.args_schema

    def get_input_schema(self) -> type[BaseModel]:
        return self.args_schema


Run = Callable[..., Any]


async def run_in_middleware(veto: Veto, args: dict[str, Any], schema: Any = TransferArgs) -> tuple[Any, list[Any]]:
    ran: list[Any] = []
    item = {"name": "transfer_funds", "args": args, "id": "call-1", "type": "tool_call"}

    async def handler(request: Request) -> ToolMessage:
        ran.append(request.tool_call["args"])
        return ToolMessage("sent", "call-1")

    return await VetoMiddleware(veto).awrap_tool_call(Request(item, TransferTool(schema)), handler), ran


async def run_in_node(veto: Veto, args: dict[str, Any], schema: Any = TransferArgs) -> tuple[Any, list[Any]]:
    tool_node = ToolNode(tools=[TransferTool(schema)])
    item = {"name": "transfer_funds", "args": args, "id": "call-1", "type": "tool_call"}
    answers = await create_veto_tool_node(veto, tool_node)({"messages": [AIMessage([item])]})
    return answers["messages"][0], tool_node.received


IN_LANGCHAIN = pytest.mark.parametrize("run", [run_in_middleware, run_in_node])


@IN_LANGCHAIN
@pytest.mark.parametrize(
    ("args", "schema"),
    [
        ({"from": "ACC-1"}, TransferArgs),
        ({"amount": 10}, TransferArgsWithAlias),
        ({"amount": 10, "sum": 12000}, TransferArgsWithAlias),
        ({"amount": 10, "sum": 12000}, TransferArgsWithBothNames),
    ],
    ids=["a default", "a default, and a name LangChain ignores", "two names, one ignored", "two names"],
)
async def test_rules_see_the_value_that_langchain_uses(run: Run, args: dict[str, Any], schema: type[BaseModel]) -> None:
    answer, ran = await run(create(), args, schema)

    assert "Limit transfers" in content(answer)
    assert ran == []


@IN_LANGCHAIN
async def test_an_allowed_call_only_gets_what_the_model_wrote(run: Run) -> None:
    answer, ran = await run(create(), {"from": "ACC-1", "amount": 10})

    assert content(answer) == "sent"
    assert ran == [{"from": "ACC-1", "amount": 10}]


def change_with(changes: dict[str, Any], seen: Optional[list[Any]] = None) -> list[NamedValidator]:
    def validate(context: ValidationContext) -> ValidationResult:
        if seen is not None:
            seen.append(context.arguments)
        return ValidationResult(decision="modify", modified_arguments={**context.arguments, **changes})

    return [NamedValidator(name="change", priority=10, validate=validate)]


@IN_LANGCHAIN
async def test_a_validator_sees_every_name_and_default_and_can_change_them(run: Run) -> None:
    seen: list[Any] = []
    veto = create(validators=change_with({"from_": "ACC-2", "amount": 5}, seen))
    payments = [{"currency": "USD"}, {"currency": "EUR", "sum": 1}, {"currency": "TRY", "amount": 1}]

    _, ran = await run(veto, {"from": "ACC-1", "payments": payments})

    complete = [
        {"currency": "USD", "sum": 12000},
        {"currency": "EUR", "sum": 1},
        {"currency": "TRY", "sum": 12000, "amount": 12000},
    ]
    assert seen[0] == {"from": "ACC-1", "from_": "ACC-1", "amount": 12000, "payments": complete}
    assert ran == [{"from": "ACC-2", "payments": payments, "amount": 5}]


@IN_LANGCHAIN
@pytest.mark.parametrize("schema", [TransferArgsWithAlias, TransferArgsWithBothNames])
async def test_langchain_finds_what_a_validator_changed(run: Run, schema: type[BaseModel]) -> None:
    veto = create(validators=change_with({"amount": 5}))

    _, ran = await run(veto, {"amount": 12000}, schema)

    assert [schema(**args).amount for args in ran] == [5]


@dataclass
class HumanMessage:
    content: str


@dataclass
class AIMessage:
    tool_calls: list[dict[str, Any]] = field(default_factory=list)

    def model_copy(self, *, update: dict[str, Any]) -> "AIMessage":
        return replace(self, **update)


@dataclass
class ToolMessage:
    content: str
    tool_call_id: str


@dataclass
class State:
    messages: list[Any]


class ToolNode:
    """Finds the calls to run the way LangGraph's ToolNode does."""

    def __init__(self, messages_key: str = "messages", tools: Iterable[Any] = ()) -> None:
        self._messages_key = messages_key
        self.tools_by_name = {tool.name: tool for tool in tools}
        self.received: list[dict[str, Any]] = []

    @property
    def sent(self) -> list[int]:
        return [args["amount"] for args in self.received]

    async def ainvoke(self, state: Any) -> Any:
        if isinstance(state, dict) and state.get("__type") == "tool_call_with_context":
            calls = [state["tool_call"]]
        elif isinstance(state, list) and isinstance(state[-1], dict):
            calls = state
        else:
            messages = state if isinstance(state, list) else None
            if messages is None:
                messages = state.get(self._messages_key) if isinstance(state, dict) else state.messages
            calls = next(m for m in reversed(messages) if isinstance(m, AIMessage)).tool_calls

        self.received += [item["args"] for item in calls]
        answers = [ToolMessage("sent", item["id"]) for item in calls]
        of_messages = isinstance(state, list) and not isinstance(state[-1], dict)
        return answers if of_messages else {self._messages_key: answers}


HELLO = HumanMessage("pay")
STATES: dict[str, tuple[str, Callable[[dict[str, Any]], Any]]] = {
    "the model's message last": ("messages", lambda item: {"messages": [HELLO, AIMessage([item])]}),
    "a message after the model's": ("messages", lambda item: {"messages": [AIMessage([item]), HELLO]}),
    "another key": ("chat", lambda item: {"chat": [AIMessage([item])]}),
    "an object": ("messages", lambda item: State([AIMessage([item])])),
    "a list of messages": ("messages", lambda item: [HELLO, AIMessage([item])]),
    "a list of calls": ("messages", lambda item: [item]),
    "one call with the state": (
        "messages",
        lambda item: {"__type": "tool_call_with_context", "tool_call": item, "state": {"messages": []}},
    ),
}


def get_answers(result: Any, key: str) -> list[str]:
    return [content(message) for message in (result[key] if isinstance(result, dict) else result)]


@pytest.mark.parametrize("action", ["block", "require_approval"])
@pytest.mark.parametrize("state", STATES)
async def test_node_stops_every_call_the_tool_node_would_run(state: str, action: str) -> None:
    key, build = STATES[state]
    tool_node = ToolNode(key)
    node = create_veto_tool_node(create(action), tool_node)

    [refusal] = get_answers(await node(build(call(12000))), key)
    assert "Limit transfers" in refusal
    assert tool_node.sent == []

    assert get_answers(await node(build(call(10))), key) == ["sent"]
    assert tool_node.sent == [10]


async def test_node_runs_only_the_approved_calls() -> None:
    tool_node = ToolNode()
    state = {"messages": [AIMessage([call(12000, "a"), call(10, "b"), call(5000, "c")]), HELLO]}

    answers = (await create_veto_tool_node(create(), tool_node)(state))["messages"]

    assert tool_node.sent == [10]
    assert ["Limit transfers" in content(answer) for answer in answers] == [True, True, False]
    assert len(state["messages"][0].tool_calls) == 3  # type: ignore[union-attr]


async def test_node_passes_on_what_a_validator_changed() -> None:
    tool_node = ToolNode()

    await create_veto_tool_node(create(validators=[LOWER_AMOUNT]), tool_node)({"messages": [AIMessage([call(12000)])]})

    assert tool_node.sent == [500]


async def test_node_puts_denials_next_to_a_command() -> None:
    command = object()

    class CommandNode(ToolNode):
        async def ainvoke(self, state: Any) -> Any:
            return [command]

    [denied, returned] = await create_veto_tool_node(create(), CommandNode())(
        {"messages": [AIMessage([call(12000, "a"), call(10, "b")])]}
    )

    assert "Limit transfers" in content(denied["messages"][0])
    assert returned is command


@pytest.mark.parametrize("state", [{"messages": [HELLO]}, {"chat": [AIMessage([call(12000)])]}, []])
async def test_node_refuses_a_state_where_it_finds_no_calls(state: Any) -> None:
    tool_node = ToolNode()

    with pytest.raises(ValueError, match="found no message from the model"):
        await create_veto_tool_node(create(), tool_node)(state)

    assert tool_node.sent == []


@pytest.mark.parametrize("mode", ["log", "shadow"])
@pytest.mark.parametrize("action", ["block", "require_approval"])
async def test_log_and_shadow_modes_run_the_tool(mode: str, action: str) -> None:
    veto = create(action, mode)
    tool_node = ToolNode()

    await create_veto_tool_node(veto, tool_node)({"messages": [AIMessage([call(12000)])]})
    answer = VetoMiddleware(veto).wrap_tool_call(Request(call(12000)), lambda request: "sent")

    assert tool_node.sent == [12000]
    assert answer == "sent"
