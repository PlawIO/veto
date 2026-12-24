"""The LangChain middleware and the LangGraph node, with stand-ins for what those packages pass them."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, ClassVar, Optional
from unittest.mock import ANY
from uuid import UUID

import pytest
from pydantic import (
    AfterValidator,
    AnyUrl,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    RootModel,
    SecretStr,
    field_validator,
    model_validator,
)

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
    runtime: Any = None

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


async def test_middleware_takes_any_object_as_the_tool() -> None:
    tool = SimpleNamespace(name="transfer_funds")

    received = VetoMiddleware(create()).wrap_tool_call(Request(call(10), tool), lambda request: request.tool)

    assert received is tool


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


class SumArgs(BaseModel):
    total: int = Field(alias="sum")


@dataclass
class Tool(TransferTool):
    """Passes its only value to the function by position, whatever the model and the schema call it."""

    args_schema: Any = None

    def func(self, amount: int) -> str:
        return "sent"


Tool.__module__ = "langchain_core.tools.simple"
Run = Callable[..., Any]


async def run_in_middleware(
    veto: Veto, args: dict[str, Any], schema: Any = TransferArgs, make: Callable[[Any], Any] = TransferTool
) -> tuple[Any, list[Any]]:
    ran: list[Any] = []
    item = {"name": "transfer_funds", "args": args, "id": "call-1", "type": "tool_call"}

    async def handler(request: Request) -> ToolMessage:
        ran.append(request.tool_call["args"])
        return ToolMessage("sent", "call-1")

    return await VetoMiddleware(veto).awrap_tool_call(Request(item, make(schema)), handler), ran


async def run_in_node(
    veto: Veto, args: dict[str, Any], schema: Any = TransferArgs, make: Callable[[Any], Any] = TransferTool
) -> tuple[Any, list[Any]]:
    tool_node = ToolNode(tools=[make(schema)])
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


class Env(Enum):
    PRODUCTION = "production"

    @classmethod
    def _missing_(cls, value: Any) -> Optional["Env"]:
        return cls.PRODUCTION if value == "prod" else None


class Prices(RootModel[dict[str, int]]):
    pass


@dataclass
class Address:
    zip: int


class Order(BaseModel):
    amount: int = Field(alias="sum")
    total: Optional[int] = None

    @model_validator(mode="after")
    def add_total(self) -> "Order":
        self.total = self.amount * 2
        return self


class ConvertedArgs(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    dry_run: bool = False
    port: int = 0
    share: float = 0
    price: Optional[Decimal] = None
    ids: list[int] = []
    tags: set[str] = set()
    limits: dict[str, int] = {}
    prices: Optional[Prices] = None
    env: Optional[Env] = None
    target: str = ""
    order: Optional[Order] = None
    address: Optional[Address] = None
    next_port: Optional[int] = None

    @model_validator(mode="after")
    def add_next_port(self) -> "ConvertedArgs":
        self.next_port = self.port + 1
        return self

    @field_validator("target")
    @classmethod
    def use_full_name(cls, value: str) -> str:
        return {"prod": "production"}.get(value, value)

    @field_validator("ids", "order", mode="before")
    @classmethod
    def read_text(cls, value: Any) -> Any:
        return json.loads(value) if isinstance(value, str) else value


@IN_LANGCHAIN
@pytest.mark.parametrize(
    ("name", "written", "seen_by_rules"),
    [
        ("dry_run", "true", True),
        ("dry_run", 1, True),
        ("port", "22", 22),
        ("port", True, 1),
        ("share", "0.5", 0.5),
        ("share", 1, 1),
        ("price", "12.50", 12.5),
        ("ids", ["5", 6], [5, 6]),
        ("ids", '["5"]', [5]),
        ("tags", ["b", "a", "c"], ["b", "a", "c"]),
        ("tags", [" b "], ["b"]),
        ("limits", {"daily": "9"}, {"daily": 9}),
        ("prices", {"daily": "9"}, {"daily": 9}),
        ("env", "production", "production"),
        ("env", "prod", "production"),
        ("target", " prod ", "production"),
        ("order", {"sum": "5"}, {"sum": 5, "total": 10}),
        ("order", '{"sum": "5"}', {"sum": 5, "amount": 5, "total": 10}),
        ("address", {"zip": "10115"}, {"zip": 10115}),
    ],
)
async def test_rules_see_what_the_schema_converts(run: Run, name: str, written: Any, seen_by_rules: Any) -> None:
    seen: list[Any] = []
    veto = create(validators=change_with({}, seen))

    _, ran = await run(veto, {name: written}, ConvertedArgs)

    checked = [(type(args[name]), args[name]) for args in seen]
    assert checked[0] == (type(seen_by_rules), seen_by_rules)
    # What the model wrote gets a check of its own when it's something else.
    assert checked[1:] == ([] if checked[0] == (type(written), written) else [(type(written), written)])
    assert ran == [{name: written}]


@IN_LANGCHAIN
async def test_rules_see_what_the_schema_adds(run: Run) -> None:
    seen: list[Any] = []

    await run(create(validators=change_with({}, seen)), {"port": 22, "order": {"sum": 5}}, ConvertedArgs)

    assert [(args["next_port"], args["order"]) for args in seen] == [(23, {"sum": 5, "total": 10})]


@IN_LANGCHAIN
@pytest.mark.parametrize("target", ["prod", "production"], ids=["what the model wrote", "what the tool gets"])
async def test_a_rule_can_name_what_the_model_wrote_or_what_the_tool_gets(run: Run, target: str) -> None:
    condition = {"field": "arguments.target", "operator": "equals", "value": target}
    veto = Veto.from_rules(
        rules=[{**rule("block"), "name": f"Not on {target}", "conditions": [condition]}], log_level="silent"
    )

    answer, ran = await run(veto, {"target": "prod"}, ConvertedArgs)

    assert f"Not on {target}" in content(answer)
    assert ran == []
    assert len(list_history(veto)) == (2 if target == "prod" else 1)


@IN_LANGCHAIN
async def test_the_second_check_sees_defaults_too(run: Run) -> None:
    seen: list[Any] = []

    await run(create(validators=change_with({}, seen)), {"from": "ACC-1", "amount": "10"})

    first = {"from": "ACC-1", "from_": "ACC-1", "amount": 10, "payments": []}
    assert seen == [first, {**first, "amount": "10"}]


@IN_LANGCHAIN
async def test_a_converted_call_counts_once(run: Run) -> None:
    veto = Veto.from_rules(rules=[ONE_A_MINUTE], log_level="silent")

    first, ran_first = await run(veto, {"port": "22"}, ConvertedArgs)
    second, ran_second = await run(veto, {"port": "22"}, ConvertedArgs)

    assert (content(first), ran_first) == ("sent", [{"port": "22"}])
    assert "One transfer a minute" in content(second)
    assert ran_second == []


def replace_targets(*targets: str, with_target: Optional[str] = "test") -> list[NamedValidator]:
    """Without ``with_target``, the validator leaves the argument out."""

    def validate(context: ValidationContext) -> ValidationResult:
        arguments = {**context.arguments}
        if arguments.get("target") in targets:
            del arguments["target"]
            arguments.update({"target": with_target} if with_target else {})
        return ValidationResult(decision="modify", modified_arguments=arguments)

    return [NamedValidator(name="replace", priority=10, validate=validate)]


@IN_LANGCHAIN
async def test_a_validator_has_to_change_what_the_tool_gets(run: Run) -> None:
    async def send(validators: list[NamedValidator]) -> Any:
        return await run(create(validators=validators), {"target": "prod"}, ConvertedArgs)

    for only_written in (replace_targets("prod"), replace_targets("prod", with_target=None)):
        refused, ran = await send(only_written)
        assert "A validator changed target as the model wrote it" in content(refused)
        assert ran == []

    assert await send(replace_targets("prod", "production")) == (ANY, [{"target": "test"}])
    assert await send(replace_targets("production")) == (ANY, [{"target": "test"}])


class CentArgs(BaseModel):
    """Turns dollars into cents."""

    amount: Annotated[int, AfterValidator(lambda dollars: dollars * 100)]
    note: str = ""


@IN_LANGCHAIN
async def test_langchain_does_not_convert_what_a_validator_changed_once_more(run: Run) -> None:
    half = change_with({"amount": 250})

    refused, ran = await run(create(validators=half), {"amount": 5}, CentArgs)

    assert "A validator changed amount, and LangChain would convert the new value once more" in content(refused)
    assert ran == []
    too_much, _ = await run(create(validators=change_with({"amount": 12000})), {"amount": 5}, CentArgs)
    assert "Limit transfers" in content(too_much)
    for changes, passed_on in (({"note": "paid"}, {"amount": 5, "note": "paid"}), ({"amount": 0}, {"amount": 0})):
        assert await run(create(validators=change_with(changes)), {"amount": 5}, CentArgs) == (ANY, [passed_on])


@IN_LANGCHAIN
@pytest.mark.parametrize("mode", ["log", "shadow"])
async def test_log_and_shadow_modes_run_a_converted_call(run: Run, mode: str) -> None:
    for validators, args, schema in (
        (change_with({"amount": 250}), {"amount": 5}, CentArgs),
        (replace_targets("prod"), {"target": "prod"}, ConvertedArgs),
    ):
        answer, ran = await run(create(mode=mode, validators=validators), args, schema)

        assert (content(answer), len(ran)) == ("sent", 1)


@dataclass
class ToolWithoutSchema(TransferTool):
    """LangChain describes such a tool to the model, but it doesn't convert what the model writes."""

    args_schema: Any = None

    @property
    def tool_call_schema(self) -> type[BaseModel]:
        return ConvertedArgs

    def get_input_schema(self) -> type[BaseModel]:
        return ConvertedArgs


@IN_LANGCHAIN
async def test_rules_see_text_when_the_tool_gets_text(run: Run) -> None:
    seen: list[Any] = []

    await run(create(validators=change_with({}, seen)), {"port": "22"}, None, ToolWithoutSchema)

    assert [args["port"] for args in seen] == ["22"]


class ObjectArgs(BaseModel):
    day: Optional[date] = None
    at: Optional[datetime] = None
    wait: Optional[timedelta] = None
    path: Optional[Path] = None
    url: Optional[AnyUrl] = None
    token: Optional[SecretStr] = None
    raw: Optional[bytes] = None
    id: Optional[UUID] = None
    days: set[date] = set()
    dates: list[date] = []
    due: dict[str, date] = {}
    amount: int = 0


@IN_LANGCHAIN
async def test_rules_see_the_text_the_model_wrote_when_the_tool_gets_an_object(run: Run) -> None:
    seen: list[Any] = []
    written = {
        "day": "2026-12-24T00:00:00",
        "at": 1798070400,
        "wait": "PT1H",
        "path": "/srv//data/",
        "url": "https://EXAMPLE.com",
        "token": "secret",
        "raw": "text",
        "id": "{12345678-1234-5678-1234-567812345678}",
        "days": ["2026-12-24T00:00:00"],
        "dates": ["2026-12-24T00:00:00"],
        "due": {"rent": "2026-12-24T00:00:00"},
    }

    await run(create(validators=change_with({}, seen)), {**written, "amount": "5"}, ObjectArgs)

    assert seen == [{**written, "amount": 5}, {**written, "amount": "5"}]


@IN_LANGCHAIN
async def test_only_what_a_validator_changed_reaches_the_tool_in_another_form(run: Run) -> None:
    veto = create(validators=change_with({"port": 443}))

    _, ran = await run(veto, {"port": "22", "dry_run": "true"}, ConvertedArgs)

    assert ran == [{"port": 443, "dry_run": "true"}]


@IN_LANGCHAIN
async def test_rules_see_what_the_model_wrote_when_the_schema_refuses_it(run: Run) -> None:
    seen: list[Any] = []

    _, ran = await run(create(validators=change_with({}, seen)), {"port": "ssh", "dry_run": "true"}, ConvertedArgs)

    assert [(args["port"], args["dry_run"], args["share"]) for args in seen] == [("ssh", "true", 0)]
    assert ran == [{"port": "ssh", "dry_run": "true"}]


class RenamingArgs(BaseModel):
    amount: int
    state: dict[str, Any]

    @model_validator(mode="before")
    @classmethod
    def rename(cls, values: dict[str, Any]) -> dict[str, Any]:
        values["amount"] = values.pop("cost")
        return values


class WhatTheModelSees(BaseModel):
    amount: int


@dataclass
class ToolWithState(TransferTool):
    """LangGraph adds the state right before such a tool runs."""

    @property
    def tool_call_schema(self) -> type[BaseModel]:
        return WhatTheModelSees


@IN_LANGCHAIN
async def test_converting_needs_no_state_and_leaves_the_call_as_it_is(run: Run) -> None:
    seen: list[Any] = []
    written = {"cost": "12000"}

    answer, ran = await run(create(validators=change_with({}, seen)), written, RenamingArgs, ToolWithState)

    assert "Limit transfers" in content(answer)
    assert ran == []
    assert seen == [{"cost": "12000", "amount": 12000}]
    assert written == {"cost": "12000"}


class ArgsWithSecret(BaseModel):
    amount: int
    account: Optional[int] = None


@dataclass
class ToolWithSecret(ToolWithState):
    """LangGraph removes a secret argument that the model made up."""

    _injected_args_keys: ClassVar[frozenset[str]] = frozenset({"account"})


@IN_LANGCHAIN
async def test_a_made_up_secret_argument_does_not_keep_rules_from_seeing_the_converted_ones(run: Run) -> None:
    seen: list[Any] = []

    await run(create(validators=change_with({}, seen)), {"amount": "10", "account": "x"}, ArgsWithSecret, ToolWithSecret)

    assert [args["amount"] for args in seen] == [10, "10"]


WITH_ONE_VALUE = pytest.mark.parametrize(
    ("name", "schema"),
    [("__arg1", None), ("anything", None), ("sum", SumArgs), ("sum", {"properties": {"sum": {"type": "integer"}}})],
    ids=["no schema", "no schema, and a name of the model's own", "a schema", "a JSON schema"],
)


@IN_LANGCHAIN
@WITH_ONE_VALUE
async def test_rules_see_what_the_function_calls_the_only_value_of_a_tool(run: Run, name: str, schema: Any) -> None:
    answer, ran = await run(create(), {name: 12000}, schema, Tool)

    assert "Limit transfers" in content(answer)
    assert ran == []
    assert await run(create(), {name: 10}, schema, Tool) == (ANY, [{name: 10}])


@IN_LANGCHAIN
@WITH_ONE_VALUE
async def test_langchain_gets_one_value_after_a_validator_changed_it(run: Run, name: str, schema: Any) -> None:
    _, ran = await run(create(validators=change_with({"amount": 5})), {name: 12000}, schema, Tool)

    assert ran == [{name: 5}]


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


@dataclass
class Runtime:
    """LangGraph's ToolRuntime."""

    tools: list[Any]


class RunnableTool:
    _injected_args_keys = frozenset({"runtime"})

    def __init__(self, name: str = "transfer_funds", args_schema: Any = None) -> None:
        self.name = name
        self.args_schema = args_schema
        self.tags: list[str] = []
        self.ran: list[Any] = []
        self.runs = 0

    def invoke(self, input: Any, config: Any = None) -> Any:
        self.runs += 1
        if input == "a question":
            return "an answer"
        self.ran.append(input["args"])
        return ToolMessage(f"sent {self.tags}", input["id"])

    async def ainvoke(self, input: Any, config: Any = None) -> Any:
        return self.invoke(input, config)


#: Other middleware that gets the request after Veto. It returns the requests that it calls its handler with.
Review = Callable[[Request], list[Request]]
Send = Callable[..., Any]


def start_call(tools: Iterable[Any], args: dict[str, Any]) -> Request:
    listed = list(tools)
    tool_call = {"name": listed[0].name, "args": args, "id": "call-1", "type": "tool_call"}
    return Request(tool_call, listed[0], Runtime(listed))


def add_runtime(request: Request) -> dict[str, Any]:
    return {**request.tool_call, "args": {**request.tool_call["args"], "runtime": request.runtime}}


async def send(middleware: VetoMiddleware, request: Request, review: Review) -> Any:
    def handler(request: Request) -> Any:
        return [each.tool.invoke(add_runtime(each)) for each in review(request)][-1]

    return middleware.wrap_tool_call(request, handler)


async def send_async(middleware: VetoMiddleware, request: Request, review: Review) -> Any:
    async def handler(request: Request) -> Any:
        return [await each.tool.ainvoke(add_runtime(each)) for each in review(request)][-1]

    return await middleware.awrap_tool_call(request, handler)


IN_BOTH_WAYS = pytest.mark.parametrize("send", [send, send_async])


def edit(request: Request, args: dict[str, Any], name: str = "transfer_funds") -> Request:
    """Change a call the way LangChain's HumanInTheLoopMiddleware does it for a reviewer."""
    tool_call = {**request.tool_call, "name": name, "args": args}
    if name == request.tool_call["name"]:
        return request.override(tool_call=tool_call)
    return request.override(tool_call=tool_call, tool=next(tool for tool in request.runtime.tools if tool.name == name))


def list_history(veto: Veto) -> list[tuple[str, Any, str]]:
    entries = json.loads(veto.export_decisions("json"))
    return [(entry["tool_name"], entry["arguments"].get("amount"), entry["decision"]) for entry in entries]


@IN_BOTH_WAYS
async def test_a_reviewers_edit_is_checked(send: Send) -> None:
    tool, veto = RunnableTool(), create()

    refused = await send(VetoMiddleware(veto), start_call([tool], {"amount": 1}), lambda it: [edit(it, {"amount": 12000})])
    allowed = await send(VetoMiddleware(veto), start_call([tool], {"amount": 2}), lambda it: [edit(it, {"amount": 20})])

    assert "Limit transfers" in content(refused)
    assert content(allowed) == "sent []"
    assert [args["amount"] for args in tool.ran] == [20]
    assert [(amount, decision) for _, amount, decision in list_history(veto)] == [
        (1, "allow"), (12000, "deny"), (2, "allow"), (20, "allow")
    ]


@IN_BOTH_WAYS
@pytest.mark.parametrize(("amount", "runs"), [(12000, []), (10, [10])])
async def test_an_edit_to_another_tool_is_checked_under_its_name(send: Send, amount: int, runs: list[int]) -> None:
    refund, transfer, veto = RunnableTool("refund"), RunnableTool(), create()

    await send(
        VetoMiddleware(veto),
        start_call([refund, transfer], {"amount": 12000}),
        lambda request: [edit(request, {"amount": amount}, "transfer_funds")],
    )

    assert refund.ran == []
    assert [args["amount"] for args in transfer.ran] == runs
    assert list_history(veto)[1] == ("transfer_funds", amount, "allow" if runs else "deny")


@IN_BOTH_WAYS
async def test_a_call_is_checked_under_the_name_of_the_tool_that_runs(send: Send) -> None:
    refund, transfer = RunnableTool("refund"), RunnableTool()

    refused = await send(
        VetoMiddleware(create()),
        start_call([refund, transfer], {"amount": 12000}),
        lambda request: [request.override(tool=request.runtime.tools[1])],
    )

    assert "Limit transfers" in content(refused)
    assert transfer.ran == []


ONE_A_MINUTE = {
    "id": "one", "name": "One transfer a minute", "action": "block", "tools": ["transfer_funds"],
    "blocked_by": [{"tool": "transfer_funds", "within": 60}],
}


def copy_tool(request: Request, copy_it: Callable[[Any], Any] = copy.copy) -> Request:
    """Change the tool the way LangChain's PIIMiddleware does it."""
    tool = copy_it(request.tool)
    tool.tags = ["nostream"]
    return request.override(tool=tool)


@IN_BOTH_WAYS
@pytest.mark.parametrize(
    ("args", "schema"),
    [({"amount": 10}, None), ({"amount": "10"}, TransferArgsWithBothNames), ({"sum": 10}, TransferArgsWithAlias), ({}, TransferArgsWithAlias)],
    ids=["as the tool gets it", "text", "an alias", "a default"],
)
@pytest.mark.parametrize(
    "review", [lambda it: [it], lambda it: [it, it], lambda it: [copy_tool(it)]], ids=["runs", "is retried", "has a changed tool"]
)
async def test_a_call_nobody_edits_is_checked_and_counted_once(
    send: Send, args: dict[str, Any], schema: Any, review: Review
) -> None:
    tool, seen = RunnableTool(args_schema=schema), []
    veto = Veto.from_rules(rules=[ONE_A_MINUTE], validators=change_with({}, seen), log_level="silent")

    assert "sent" in content(await send(VetoMiddleware(veto), start_call([tool], args), review))

    assert (len(seen), len(list_history(veto))) == (1, 1)
    assert "One transfer a minute" in content(await send(VetoMiddleware(veto), start_call([tool], args), review))


@IN_BOTH_WAYS
async def test_an_edited_call_counts_once(send: Send) -> None:
    tool, veto = RunnableTool(), Veto.from_rules(rules=[ONE_A_MINUTE], log_level="silent")
    middleware = VetoMiddleware(veto)

    await send(middleware, start_call([tool], {"amount": 1}), lambda request: [edit(request, {"amount": 2})])
    refused = await send(middleware, start_call([tool], {"amount": 3}), lambda request: [request])

    assert "One transfer a minute" in content(refused)
    assert [args["amount"] for args in tool.ran] == [2]
    assert [(amount, decision) for _, amount, decision in list_history(veto)] == [(1, "allow"), (2, "allow"), (3, "deny")]


@IN_BOTH_WAYS
async def test_an_older_call_blocks_an_edited_one(send: Send) -> None:
    only_large = {**ONE_A_MINUTE, "conditions": [{"field": "arguments.amount", "operator": "greater_than", "value": 10}]}
    tool, middleware = RunnableTool(), VetoMiddleware(Veto.from_rules(rules=[only_large], log_level="silent"))
    await send(middleware, start_call([tool], {"amount": 1}), lambda request: [request])

    refused = await send(middleware, start_call([tool], {"amount": 2}), lambda request: [edit(request, {"amount": 20})])

    assert "One transfer a minute" in content(refused)
    assert [args["amount"] for args in tool.ran] == [1]


@IN_BOTH_WAYS
async def test_a_tool_that_runs_again_with_other_arguments_counts_twice(send: Send) -> None:
    tool, veto = RunnableTool(), Veto.from_rules(rules=[ONE_A_MINUTE], log_level="silent")

    answer = await send(
        VetoMiddleware(veto), start_call([tool], {"amount": 1}), lambda it: [it, edit(it, {"amount": 2})]
    )

    assert "One transfer a minute" in content(answer)
    assert [args["amount"] for args in tool.ran] == [1]


@IN_BOTH_WAYS
@pytest.mark.parametrize("copy_it", [copy.copy, copy.deepcopy])
async def test_other_middleware_may_change_its_copy_of_a_tool(send: Send, copy_it: Callable[[Any], Any]) -> None:
    tool, veto = RunnableTool(), create()

    answer = await send(VetoMiddleware(veto), start_call([tool], {"amount": 1}), lambda it: [copy_tool(it, copy_it)])
    refused = await send(
        VetoMiddleware(veto),
        start_call([tool], {"amount": 2}),
        lambda it: [edit(copy_tool(it, copy_it), {"amount": 12000})],
    )

    assert content(answer) == "sent ['nostream']"
    assert "Limit transfers" in content(refused)
    assert [amount for _, amount, _ in list_history(veto)] == [1, 2, 12000]


class ToolWithClient(BaseModel):
    name: str = "transfer_funds"
    _client: str = PrivateAttr("the app's client")

    def invoke(self, input: Any, config: Any = None) -> Any:
        return ToolMessage(f"sent with {self._client}", input["id"])

    async def ainvoke(self, input: Any, config: Any = None) -> Any:
        return self.invoke(input, config)


@IN_BOTH_WAYS
async def test_other_middleware_may_set_a_private_attribute_of_a_tool(send: Send) -> None:
    def use_own_client(request: Request) -> list[Request]:
        request.tool._client = "ada's client"
        return [request]

    answer = await send(VetoMiddleware(create()), start_call([ToolWithClient()], {"amount": 1}), use_own_client)

    assert content(answer) == "sent with ada's client"


@IN_BOTH_WAYS
async def test_the_agents_own_tool_runs_and_sees_the_agents_own_tools(send: Send) -> None:
    tool, other = RunnableTool(), RunnableTool("other")

    for review in (lambda it: [it], lambda it: [edit(it, {"amount": 2})]):
        await send(VetoMiddleware(create()), start_call([tool, other], {"amount": 1}), review)

    assert tool.runs == 2
    assert all(args["runtime"].tools == [tool, other] for args in tool.ran)


async def test_a_copy_of_a_tool_does_not_run_the_apps_class_hooks() -> None:
    registered: list[str] = []

    class Registered(BaseModel):
        name: str = "transfer_funds"
        invoke: ClassVar[Any] = RunnableTool.invoke

        def __init_subclass__(cls, **kwargs: Any) -> None:
            registered.append("Python")

        @classmethod
        def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
            registered.append("Pydantic")

    class Transfer(Registered):
        pass

    seen: list[Any] = []
    middleware = VetoMiddleware(create())
    middleware.wrap_tool_call(start_call([Transfer()], {"amount": 1}), lambda request: seen.append(request.tool))

    assert registered == ["Python", "Pydantic"]
    assert isinstance(seen[0], Transfer)


@IN_BOTH_WAYS
async def test_other_middleware_may_run_a_tool_itself(send: Send) -> None:
    tool, answers = RunnableTool(), []

    await send(
        VetoMiddleware(create()),
        start_call([tool], {"amount": 1}),
        lambda request: [answers.append(request.tool.invoke("a question")) or request],
    )

    assert answers == ["an answer"]


async def test_two_vetos_in_one_agent_both_check_an_edit() -> None:
    first, second, tool = create(), create(), RunnableTool()

    async def handler(request: Request) -> Any:
        return await send_async(VetoMiddleware(second), request, lambda it: [edit(it, {"amount": 20})])

    await VetoMiddleware(first).awrap_tool_call(start_call([tool], {"amount": 1}), handler)

    assert [args["amount"] for args in tool.ran] == [20]
    assert [[amount for _, amount, _ in list_history(veto)] for veto in (first, second)] == [[1, 20], [1, 20]]


@IN_BOTH_WAYS
async def test_an_edited_call_reports_and_answers_like_any_other(send: Send) -> None:
    reported: list[Any] = []
    middleware = VetoMiddleware(
        create(validators=change_with({"note": "checked", "runtime": "made up"})),
        on_allow=lambda name, args: reported.append(("allow", name, args)),
        on_deny=lambda name, args, reason: reported.append(("deny", name, args)),
        throw_on_deny=True,
    )
    tool = RunnableTool()

    await send(middleware, start_call([tool], {"amount": 1}), lambda it: [edit(it, {"amount": 2})])
    with pytest.raises(ToolCallDeniedError, match="Limit transfers"):
        await send(middleware, start_call([tool], {"amount": 3}), lambda it: [edit(it, {"amount": 12000})])

    assert tool.ran == [{"amount": 2, "note": "checked", "runtime": Runtime([tool])}]
    assert reported == [
        ("allow", "transfer_funds", {"amount": 1}),
        ("allow", "transfer_funds", {"amount": 2}),
        ("allow", "transfer_funds", {"amount": 3}),
        ("deny", "transfer_funds", {"amount": 12000}),
    ]


@pytest.mark.parametrize("mode", ["log", "shadow"])
@pytest.mark.parametrize("action", ["block", "require_approval"])
async def test_log_and_shadow_modes_run_the_tool(mode: str, action: str) -> None:
    veto = create(action, mode)
    tool_node = ToolNode()

    await create_veto_tool_node(veto, tool_node)({"messages": [AIMessage([call(12000)])]})
    answer = VetoMiddleware(veto).wrap_tool_call(Request(call(12000)), lambda request: "sent")

    assert tool_node.sent == [12000]
    assert answer == "sent"
