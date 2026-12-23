"""
PydanticAI function-wrapper integration for Veto.

PydanticAI tools are plain async functions, so this integration provides
helpers for wrapping async handlers and decorators with ``veto.guard()``.
"""

from __future__ import annotations

import inspect
from functools import partial
from typing import TYPE_CHECKING, Any, Awaitable, Callable, TypeVar, cast

from veto.core.tool_functions import check_named_function
from veto.integrations.guarded import guard_or_raise, return_unchanged

if TYPE_CHECKING:
    from veto.core.veto import Veto

HandlerT = TypeVar("HandlerT", bound=Callable[..., Awaitable[Any]])


def wrap_pydanticai_tool(
    veto: "Veto",
    tool_name: str,
    handler: HandlerT,
) -> HandlerT:
    """
    Wrap a PydanticAI async tool handler with Veto validation.

    A call that a rule blocks, or that needs an approval, raises
    ``ToolCallDeniedError``.

    Args:
        veto: Initialized ``Veto`` instance.
        tool_name: Tool name to validate against.
        handler: Original async tool handler.

    Returns:
        Wrapped async handler.
    """
    if not inspect.iscoroutinefunction(handler):
        raise TypeError("PydanticAI tool handler must be an async function")

    checked = check_named_function(
        handler,
        approve=partial(guard_or_raise, veto, tool_name),
        release=partial(return_unchanged, tool_name),
    )
    return cast(HandlerT, checked)


def create_veto_tool_decorator(
    veto: "Veto",
    tool_name: str,
) -> Callable[[HandlerT], HandlerT]:
    """
    Create a decorator that applies Veto validation to async tool handlers.
    """

    def decorator(handler: HandlerT) -> HandlerT:
        if not inspect.iscoroutinefunction(handler):
            raise TypeError("Veto tool decorator can only wrap async functions")
        return cast(HandlerT, wrap_pydanticai_tool(veto, tool_name, handler))

    return decorator


__all__ = [
    "wrap_pydanticai_tool",
    "create_veto_tool_decorator",
]
