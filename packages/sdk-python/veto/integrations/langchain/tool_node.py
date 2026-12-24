"""
LangGraph ToolNode wrapper for Veto.

Validates every tool call from the model's response before delegating to
the actual ``ToolNode`` for execution. Denied calls return a ``ToolMessage``
with the denial reason instead of executing the tool.

Usage::

    from langgraph.prebuilt import ToolNode
    from veto import Veto, VetoOptions
    from veto.integrations.langchain import create_veto_tool_node

    veto = await Veto.init(VetoOptions(api_key="your-key"))
    tool_node = ToolNode([search_tool, email_tool])
    veto_tool_node = create_veto_tool_node(veto, tool_node)

    # Use veto_tool_node in your LangGraph graph
    graph = StateGraph(MessagesState)
    graph.add_node("tools", veto_tool_node)
"""

from __future__ import annotations

import copy
import inspect
import logging
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Callable, Optional

from veto.core.interceptor import InterceptionResult
from veto.core.langchain_arguments import LangChainArguments
from veto.core.passed_arguments import copy_data, describe_change
from veto.integrations.langchain.middleware import create_denial_message
from veto.types.tool import ToolCall
from veto.utils.id import generate_tool_call_id

if TYPE_CHECKING:
    from veto.core.veto import Veto

logger = logging.getLogger("veto.integrations.langchain")


def create_veto_tool_node(
    veto: "Veto",
    tool_node: Any,
    *,
    on_allow: Optional[Callable[..., Any]] = None,
    on_deny: Optional[Callable[..., Any]] = None,
) -> Callable[..., Any]:
    """
    Wrap a LangGraph ``ToolNode`` with Veto validation.

    Returns an async function with the same signature as a LangGraph node
    that validates each tool call the ``ToolNode`` is about to run before
    delegating to it. A call that needs an approval nobody has given is denied.

    Args:
        veto: An initialized ``Veto`` instance.
        tool_node: A LangGraph ``ToolNode`` instance.
        on_allow: Optional callback ``(tool_name, args) -> None``.
        on_deny: Optional callback ``(tool_name, args, reason) -> None``.

    Returns:
        An async function usable as a LangGraph node.
    """
    messages_key = getattr(tool_node, "_messages_key", None) or getattr(
        tool_node, "messages_key", "messages"
    )

    async def validated_tool_node(state: Any) -> Any:
        tool_calls, with_calls = _find_calls(state, messages_key)

        denials: list[Any] = []

        async def deny(tc: Any, call_id: str, reason: str) -> None:
            logger.info("BLOCKED %s: %s", tc["name"], reason)
            denials.append(create_denial_message(call_id, tc["name"], reason))
            if on_deny is not None:
                ret = on_deny(tc["name"], tc["args"], reason)
                if inspect.isawaitable(ret):
                    await ret

        # Validate ALL tool calls before running any.
        allowed: list[tuple[Any, str, InterceptionResult]] = []
        for tc in tool_calls:
            name, args = tc["name"], tc["args"]
            call_id = tc.get("id") or generate_tool_call_id()
            arguments = LangChainArguments(getattr(tool_node, "tools_by_name", {}).get(name))
            passed = arguments.watch(args)
            validation = await veto.validate_tool_call(
                ToolCall(id=call_id, name=name, arguments=passed.shown), passed
            )

            if not validation.allowed:
                await deny(tc, call_id, validation.validation_result.reason or "Policy violation")
                continue

            logger.info("ALLOWED %s", name)
            if on_allow is not None:
                ret = on_allow(name, args)
                if inspect.isawaitable(ret):
                    await ret
            if validation.final_arguments != passed.shown:
                tc = {**tc, "args": arguments.restore(args, passed.shown, validation.final_arguments)}
            allowed.append((tc, call_id, validation))

        # While one call waited for an approval, the arguments of another may have changed.
        while late := [item for item in allowed if not item[2].aggregated_result.is_current()]:
            allowed = [item for item in allowed if all(item is not other for other in late)]
            for tc, call_id, _ in late:
                await deny(tc, call_id, describe_change(tc["name"]))

        denied = denials if _is_message_list(state) else {messages_key: denials}
        if denials and not allowed:
            return denied
        # LangGraph runs the app's callbacks before a tool. They can't change these copies.
        result = await tool_node.ainvoke(with_calls([{**tc, "args": copy_data(tc["args"])} for tc, _, _ in allowed]))
        return _add_denials(denied, result) if denials else result

    return validated_tool_node


def _is_message_list(state: Any) -> bool:
    return isinstance(state, list) and not _is_call_list(state)


def _is_call_list(state: Any) -> bool:
    return (
        isinstance(state, list)
        and bool(state)
        and isinstance(state[-1], Mapping)
        and state[-1].get("type") == "tool_call"
    )


def _find_calls(state: Any, messages_key: str) -> tuple[list[Any], Callable[[list[Any]], Any]]:
    """Return the calls that LangGraph's ToolNode would run, and how to pass it other calls instead."""
    if _is_call_list(state):
        return state, lambda calls: calls
    if isinstance(state, Mapping) and state.get("__type") == "tool_call_with_context":
        return [state["tool_call"]], lambda calls: {**state, "tool_call": calls[0]}

    if isinstance(state, list):
        messages = state
    elif isinstance(state, Mapping):
        messages = state.get(messages_key) or []
    else:
        messages = getattr(state, messages_key, None) or []

    # LangGraph runs the calls in the model's latest message, even when other messages follow it.
    index = next((i for i in reversed(range(len(messages))) if hasattr(messages[i], "tool_calls")), None)
    if index is None:
        raise ValueError(
            f"Veto found no message from the model under {messages_key!r}, so it can't check "
            "which tools LangGraph would run."
        )

    def with_calls(calls: list[Any]) -> Any:
        message = messages[index]
        copy_message = getattr(message, "model_copy", None) or message.copy
        changed = [*messages]
        changed[index] = copy_message(update={"tool_calls": calls})
        if isinstance(state, list):
            return changed
        if isinstance(state, Mapping):
            return {**state, messages_key: changed}
        updated = copy.copy(state)
        object.__setattr__(updated, messages_key, changed)
        return updated

    return list(messages[index].tool_calls or []), with_calls


def _add_denials(denied: Any, result: Any) -> Any:
    """Put the messages for denied calls in front of what the ToolNode returned for the others."""
    if isinstance(denied, dict) and isinstance(result, Mapping):
        return {**result, **{key: [*messages, *(result.get(key) or [])] for key, messages in denied.items()}}
    if isinstance(denied, list) and all(hasattr(item, "tool_call_id") for item in result):
        return [*denied, *result]
    # A tool returned a Command, so LangGraph takes a list with one update per item.
    return [denied, *result]
