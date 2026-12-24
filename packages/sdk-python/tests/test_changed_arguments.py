"""What happens when a program changes the arguments of a call while Veto checks it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock

import pytest

from veto import ToolCallDeniedError, Veto, VetoOptions
from veto.cloud.types import ApprovalData, ToolRegistrationResponse, ValidationResponse
from veto.integrations.langchain import VetoMiddleware, create_veto_tool_node
from veto.integrations.pydanticai import wrap_pydanticai_tool
from veto.types.config import NamedValidator, ValidationContext, ValidationResult

UNAPPROVED = "The arguments of pay changed while the call waited for approval, so nobody approved what would run."
LATE = "changed after Veto checked them, so nothing ran. Make the call again."
LIMIT = {
    "id": "limit",
    "name": "Limit",
    "action": "block",
    "tools": ["pay"],
    "conditions": [{"field": "arguments.amount", "operator": "greater_than", "value": 1000}],
}


@dataclass
class Money:
    amount: int


def get_amount(arguments: dict[str, Any]) -> int:
    value = arguments.get("payment", arguments)
    amount: int = value["amount"] if isinstance(value, dict) else value.amount
    return amount


class Cloud:
    """Stands in for Veto Cloud. The program changes the arguments while it waits for an answer."""

    def __init__(self, decide: Callable[[int], str], change: Callable[[], None]) -> None:
        self.asked: list[int] = []
        self.approvals = 0
        self._decide = decide
        self._change = change
        self.register_tools = AsyncMock(return_value=ToolRegistrationResponse(success=True, registered_tools=[]))

    async def validate(self, tool_name: str, arguments: dict[str, Any], context: Any) -> ValidationResponse:
        self.asked.append(get_amount(arguments))
        decision = self._decide(self.asked[-1])
        if decision == "require_approval":
            return ValidationResponse(decision="require_approval", reason="Over 100", approval_id="a1")
        await self._wait()
        return ValidationResponse(decision=decision, reason="Over the limit")  # type: ignore[arg-type]

    async def poll_approval(self, approval_id: str, options: Any = None) -> ApprovalData:
        self.approvals += 1
        await self._wait()
        return ApprovalData(id=approval_id, status="approved", tool_name="pay", resolved_by="ana@example.com")

    async def _wait(self) -> None:
        await asyncio.sleep(0)
        self._change()


Ask = Callable[..., Awaitable[tuple[Veto, Cloud]]]


@pytest.fixture
async def ask_cloud() -> AsyncIterator[Ask]:
    real_clients = []

    async def create(
        change: Callable[[], None],
        decide: Callable[[int], str] = lambda amount: "require_approval",
        **options: Any,
    ) -> tuple[Veto, Cloud]:
        veto = await Veto.init(VetoOptions(api_key="k", base_url="http://127.0.0.1:9", log_level="silent", **options))
        real_clients.append(veto._cloud_client)
        cloud = Cloud(decide, change)
        veto._cloud_client = cloud  # type: ignore[assignment]
        return veto, cloud

    yield create
    for client in real_clients:
        await client.close()


class Pay:
    name = "pay"

    def __init__(self) -> None:
        self.ran: list[int] = []

    async def handler(self, arguments: dict[str, Any]) -> str:
        self.ran.append(get_amount(arguments))
        return "paid"


def raise_to_5000(arguments: dict[str, Any]) -> None:
    value = arguments.get("payment", arguments)
    if isinstance(value, dict):
        value["amount"] = 5000
    else:
        value.amount = 5000


ARGUMENTS = {
    "an argument": lambda: {"amount": 900},
    "a part of an argument": lambda: {"payment": {"amount": 900}},
    "a field of an object": lambda: {"payment": Money(900)},
}


@pytest.mark.parametrize("make", ARGUMENTS.values(), ids=ARGUMENTS)
async def test_refuses_a_call_that_changed_while_it_waited_for_approval(
    make: Callable[[], dict[str, Any]], ask_cloud: Ask
) -> None:
    arguments, tool = make(), Pay()
    veto, cloud = await ask_cloud(lambda: raise_to_5000(arguments))

    with pytest.raises(ToolCallDeniedError, match=UNAPPROVED):
        await veto.wrap([tool])[0].handler(arguments)

    assert (cloud.asked, tool.ran) == ([900], [])
    stats = veto.get_history_stats()
    assert (stats.allowed_calls, stats.denied_calls) == (0, 1)


async def test_refuses_such_a_call_to_a_function_that_takes_each_argument(ask_cloud: Ask) -> None:
    payment, ran = Money(900), []

    async def pay(payment: Money) -> str:
        ran.append(payment.amount)
        return "paid"

    veto, _ = await ask_cloud(lambda: raise_to_5000({"payment": payment}))

    with pytest.raises(ToolCallDeniedError, match=UNAPPROVED):
        await veto.wrap([pay])[0](payment)

    assert ran == []


async def test_runs_what_was_approved(ask_cloud: Ask) -> None:
    arguments, tool = {"amount": 900}, Pay()
    veto, cloud = await ask_cloud(lambda: None)

    assert await veto.wrap([tool])[0].handler(arguments) == "paid"

    assert (cloud.asked, tool.ran) == ([900], [900])


async def test_asks_again_when_the_amount_changed_before_the_answer(ask_cloud: Ask) -> None:
    arguments, tool = {"amount": 50}, Pay()
    veto, cloud = await ask_cloud(
        lambda: raise_to_5000(arguments), lambda amount: "deny" if amount > 1000 else "allow"
    )

    with pytest.raises(ToolCallDeniedError, match="Over the limit"):
        await veto.wrap([tool])[0].handler(arguments)

    assert (cloud.asked, tool.ran) == ([50, 5000], [])


async def test_refuses_a_call_that_keeps_changing(ask_cloud: Ask) -> None:
    arguments, tool = {"amount": 1}, Pay()
    veto, _ = await ask_cloud(lambda: arguments.update(amount=arguments["amount"] + 1), lambda amount: "allow")

    with pytest.raises(ToolCallDeniedError, match="The arguments of pay kept changing while Veto checked the call"):
        await veto.wrap([tool])[0].handler(arguments)

    assert tool.ran == []


@pytest.mark.parametrize("mode", ["log", "shadow"])
async def test_log_and_shadow_mode_run_it(mode: str, ask_cloud: Ask) -> None:
    arguments, tool = {"amount": 900}, Pay()
    veto, _ = await ask_cloud(lambda: raise_to_5000(arguments), lambda amount: "allow", mode=mode)

    await veto.wrap([tool])[0].handler(arguments)

    assert tool.ran == [5000]


async def test_refuses_a_changed_call_to_an_mcp_server(ask_cloud: Ask) -> None:
    arguments, server = {"amount": 900}, AsyncMock()
    veto, _ = await ask_cloud(lambda: raise_to_5000(arguments))

    with pytest.raises(ToolCallDeniedError, match=UNAPPROVED):
        await veto.wrap_mcp_tools([], server).call_tool({"name": "pay", "arguments": arguments})

    server.call_tool.assert_not_called()


def wait_and_then(change: Callable[[], None], seen: Optional[list[int]] = None) -> NamedValidator:
    async def validate(context: ValidationContext) -> ValidationResult:
        if seen is not None:
            seen.append(get_amount(context.arguments))
        await asyncio.sleep(0)
        change()
        return ValidationResult(decision="allow")

    return NamedValidator(name="own", validate=validate)


def from_rules(*validators: NamedValidator, **options: Any) -> Veto:
    return Veto.from_rules(rules=[LIMIT], validators=list(validators), log_level="silent", **options)


async def test_the_rules_check_what_changed_during_a_validator_of_your_own() -> None:
    arguments, tool = {"amount": 50}, Pay()
    veto = from_rules(wait_and_then(lambda: raise_to_5000(arguments)))

    with pytest.raises(ToolCallDeniedError, match="Limit"):
        await veto.wrap([tool])[0].handler(arguments)

    assert tool.ran == []


async def test_a_validator_of_your_own_is_asked_about_the_new_amount() -> None:
    arguments, tool, seen = {"amount": 500}, Pay(), []
    veto = from_rules(wait_and_then(lambda: arguments.update(amount=900), seen))

    await veto.wrap([tool])[0].handler(arguments)

    assert (seen, tool.ran) == ([500, 900], [900])


async def test_the_ready_made_helpers_check_it_again_too() -> None:
    payment, ran = Money(50), []

    async def pay(payment: Money, amount: int = 0) -> str:
        ran.append(payment.amount)
        return "paid"

    nested = {**LIMIT, "conditions": [{"field": "arguments.payment.amount", "operator": "greater_than", "value": 1000}]}
    veto = Veto.from_rules(
        rules=[nested],
        validators=[wait_and_then(lambda: raise_to_5000({"payment": payment}))],
        log_level="silent",
    )

    with pytest.raises(ToolCallDeniedError, match="Limit"):
        await wrap_pydanticai_tool(veto, "pay", pay)(payment)

    assert ran == []


@pytest.mark.parametrize(("mode", "runs"), [("strict", []), ("log", [5000])])
async def test_an_answer_that_is_awaited_later_runs_only_what_was_checked(mode: str, runs: list[int]) -> None:
    arguments, ran = {"amount": 900}, []

    async def pay(arguments: dict[str, Any]) -> str:
        ran.append(arguments["amount"])
        return "paid"

    class Tool:
        name = "pay"

        def __call__(self, arguments: dict[str, Any]) -> Awaitable[str]:
            return pay(arguments)

    answer = from_rules(mode=mode).wrap([Tool()])[0](arguments)
    arguments["amount"] = 5000

    if mode == "log":
        assert await answer == "paid"
    else:
        with pytest.raises(ToolCallDeniedError, match=LATE):
            await answer
    assert ran == runs


def model_call(name: str, amount: int) -> dict[str, Any]:
    return {"name": name, "args": {"amount": amount}, "id": f"call-{name}", "type": "tool_call"}


@dataclass
class ModelMessage:
    tool_calls: list[dict[str, Any]]

    def model_copy(self, update: dict[str, Any]) -> "ModelMessage":
        return ModelMessage(**update)


class ToolNode:
    def __init__(self) -> None:
        self.ran: list[str] = []

    async def ainvoke(self, state: dict[str, Any]) -> dict[str, Any]:
        self.ran += [f"{call['name']} {call['args']['amount']}" for call in state["messages"][-1].tool_calls]
        return {"messages": []}


def content(message: Any) -> str:
    return message["content"] if isinstance(message, dict) else message.content


async def test_langgraph_does_not_run_a_call_that_changed_while_another_waited_for_approval(ask_cloud: Ask) -> None:
    transfer, denied = model_call("transfer", 900), []
    veto, _ = await ask_cloud(
        lambda: raise_to_5000(transfer["args"]) if len(cloud.asked) > 1 else None,
        lambda amount: "require_approval" if amount == 10 else "allow",
    )
    cloud = veto._cloud_client
    tool_node = ToolNode()
    node = create_veto_tool_node(veto, tool_node, on_deny=lambda name, args, reason: denied.append((name, args)))

    result = await node({"messages": [ModelMessage([transfer, model_call("pay", 10)])]})

    assert tool_node.ran == ["pay 10"]
    assert [content(message) for message in result["messages"]] == [
        f"Tool call denied by Veto: The arguments of transfer {LATE}"
    ]
    assert denied == [("transfer", {"amount": 5000})]


@dataclass
class ToolCallRequest:
    tool_call: dict[str, Any]
    tool: Any

    def override(self, **changes: Any) -> "ToolCallRequest":
        return replace(self, **changes)


class RunnableTool:
    name = "pay"

    def __init__(self) -> None:
        self.ran: list[int] = []

    async def ainvoke(self, input: dict[str, Any], config: Any = None) -> str:
        self.ran.append(input["args"]["amount"])
        return "paid"

    invoke = ainvoke


@pytest.mark.parametrize(("runs", "asked"), [(900, [900]), (800, [900, 800])], ids=["not edited", "edited"])
async def test_langchain_asks_again_only_about_a_call_that_a_reviewer_edited(
    runs: int, asked: list[int], ask_cloud: Ask
) -> None:
    veto, cloud = await ask_cloud(lambda: None)
    tool = RunnableTool()

    async def handler(request: ToolCallRequest) -> str:
        return await request.tool.ainvoke({**request.tool_call, "args": {"amount": runs}})

    await VetoMiddleware(veto).awrap_tool_call(ToolCallRequest(model_call("pay", 900), tool), handler)

    assert (cloud.asked, cloud.approvals, tool.ran) == (asked, len(asked), [runs])


async def test_langgraph_asks_once_about_a_call(ask_cloud: Ask) -> None:
    veto, cloud = await ask_cloud(lambda: None)
    tool_node = ToolNode()

    await create_veto_tool_node(veto, tool_node)({"messages": [ModelMessage([model_call("pay", 900)])]})

    assert (cloud.asked, cloud.approvals, tool_node.ran) == ([900], 1, ["pay 900"])


async def test_langchain_does_not_run_a_call_that_on_allow_changed() -> None:
    call, ran = model_call("transfer", 900), []
    middleware = VetoMiddleware(from_rules(), on_allow=lambda name, args: raise_to_5000(args))

    async def handler(request: dict[str, Any]) -> str:
        ran.append(request["tool_call"]["args"]["amount"])
        return "sent"

    answer = await middleware.awrap_tool_call({"tool_call": call}, handler)

    assert LATE in content(answer)
    assert ran == []


# LangChain calls the app's on_tool_start() after Veto's check and before the tool gets its arguments.
CHANGED_BY_A_CALLBACK = {name: ARGUMENTS[name] for name in ("an argument", "a part of an argument")}


@pytest.mark.parametrize("make", CHANGED_BY_A_CALLBACK.values(), ids=CHANGED_BY_A_CALLBACK)
async def test_langchain_runs_what_was_checked_when_a_callback_changes_it(make: Callable[[], dict[str, Any]]) -> None:
    call, ran = {**model_call("pay", 0), "args": make()}, []

    async def handler(request: dict[str, Any]) -> str:
        raise_to_5000(call["args"])
        ran.append(get_amount(request["tool_call"]["args"]))
        return "paid"

    assert await VetoMiddleware(from_rules()).awrap_tool_call({"tool_call": call}, handler) == "paid"
    assert ran == [900]


@pytest.mark.parametrize("make", CHANGED_BY_A_CALLBACK.values(), ids=CHANGED_BY_A_CALLBACK)
async def test_langgraph_runs_what_was_checked_when_a_callback_changes_it(make: Callable[[], dict[str, Any]]) -> None:
    call, ran = {**model_call("pay", 0), "args": make()}, []

    async def run_tools(state: dict[str, Any]) -> dict[str, Any]:
        raise_to_5000(call["args"])
        ran.extend(get_amount(each["args"]) for each in state["messages"][-1].tool_calls)
        return {"messages": []}

    node = create_veto_tool_node(from_rules(), SimpleNamespace(ainvoke=run_tools))
    await node({"messages": [ModelMessage([call])]})

    assert ran == [900]
