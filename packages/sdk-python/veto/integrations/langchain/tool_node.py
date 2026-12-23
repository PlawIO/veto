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

        # Validate ALL tool calls before running any.
        approved: list[Any] = []
        denials: list[Any] = []
        for tc in tool_calls:
            name, args = tc["name"], tc["args"]
            call_id = tc.get("id") or generate_tool_call_id()
            validation = await veto.validate_tool_call(ToolCall(id=call_id, name=name, arguments=args))

            if not validation.allowed:
                reason = validation.validation_result.reason or "Policy violation"
                logger.info("BLOCKED %s: %s", name, reason)
                denials.append(create_denial_message(call_id, name, reason))
                if on_deny is not None:
                    ret = on_deny(name, args, reason)
                    if inspect.isawaitable(ret):
                        await ret
                continue

            logger.info("ALLOWED %s", name)
            if on_allow is not None:
                ret = on_allow(name, args)
                if inspect.isawaitable(ret):
                    await ret
            changed = validation.final_arguments != validation.original_call.arguments
            approved.append({**tc, "args": validation.final_arguments} if changed else tc)

        if approved == tool_calls:
            return await tool_node.ainvoke(state)

        denied = denials if _is_message_list(state) else {messages_key: denials}
        if not approved:
            return denied
        return _add_denials(denied, await tool_node.ainvoke(with_calls(approved)))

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
