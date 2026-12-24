"""
LangChain middleware for Veto.

Provides both a class-based middleware (``VetoMiddleware``) and a function
(``veto_wrap_tool_call``) that returns one, for use with
``langchain.agents.create_agent``.
"""

from __future__ import annotations

import inspect
import logging
from typing import TYPE_CHECKING, Any, Callable, Optional

from veto.core.interceptor import ToolCallDeniedError, deny_late_change
from veto.core.langchain_arguments import LangChainArguments
from veto.core.passed_arguments import copy_data
from veto.integrations.langchain.checks import check_call
from veto.integrations.langchain.watched_call import WatchedCall
from veto.utils.blocking import run_blocking
from veto.utils.id import generate_tool_call_id

if TYPE_CHECKING:
    from veto.core.veto import Veto

try:
    from langchain.agents.middleware import AgentMiddleware as _Base
except ImportError:
    _Base = object

logger = logging.getLogger("veto.integrations.langchain")


class VetoMiddleware(_Base):  # type: ignore[misc]
    """
    Class-based LangChain middleware that validates tool calls through Veto.

    Pass it to ``create_agent`` from ``langchain``. It checks each tool call
    before the tool runs, in agents you call with ``invoke`` and with
    ``ainvoke``. A call that needs an approval nobody has given is denied. When
    middleware after it changes a call, such as a reviewer's edit in
    ``HumanInTheLoopMiddleware``, Veto checks the call again.

    Args:
        veto: An initialized ``Veto`` instance.
        on_allow: Optional callback ``(tool_name, args) -> None``.
        on_deny: Optional callback ``(tool_name, args, reason) -> None``.
        throw_on_deny: If True, raises ``ToolCallDeniedError`` instead of
            returning a ``ToolMessage``. Defaults to False.

    Example::

        from veto.integrations.langchain import VetoMiddleware

        middleware = VetoMiddleware(
            veto,
            on_deny=lambda name, args, reason: print(f"Blocked {name}: {reason}"),
        )

        agent = create_agent(
            model="openai:gpt-4o",
            tools=[search_tool],
            middleware=[middleware],
        )
    """

    name = "VetoGuardrail"

    def __init__(
        self,
        veto: "Veto",
        *,
        on_allow: Optional[Callable[..., Any]] = None,
        on_deny: Optional[Callable[..., Any]] = None,
        throw_on_deny: bool = False,
    ) -> None:
        super().__init__()
        self._veto = veto
        self._on_allow = on_allow
        self._on_deny = on_deny
        self._throw_on_deny = throw_on_deny

    def wrap_tool_call(self, request: Any, handler: Callable[..., Any]) -> Any:
        """Validate the tool call, then pass through or deny."""
        if inspect.iscoroutinefunction(handler):
            return self.awrap_tool_call(request, handler)
        request, denial = run_blocking(self._check_request(request))
        return handler(request) if denial is None else denial

    async def awrap_tool_call(self, request: Any, handler: Callable[..., Any]) -> Any:
        """Validate the tool call, then pass through or deny."""
        request, denial = await self._check_request(request)
        if denial is not None:
            return denial
        result = handler(request)
        return await result if inspect.isawaitable(result) else result

    __call__ = wrap_tool_call

    async def _check_request(self, request: Any) -> tuple[Any, Any]:
        """Return the request to run, and the message to answer with when it's denied."""
        tc = request["tool_call"] if isinstance(request, dict) else request.tool_call
        tool = request.get("tool") if isinstance(request, dict) else getattr(request, "tool", None)
        call = WatchedCall(self._check)
        checked, denial = await call.check(tc, tool)
        return (call.pass_on(request, checked), None) if denial is None else (request, denial)

    async def _check(self, tc: Any, arguments: LangChainArguments, wrapped_call_id: str) -> tuple[Any, Any]:
        """Return the arguments to run a call with, and the message to answer with when it's denied."""
        args = tc["args"]
        call_id = tc.get("id") or generate_tool_call_id()
        tool_name = tc["name"]
        result, passed = await check_call(self._veto, tc, call_id, arguments, wrapped_call_id)

        late_change = None
        if result.allowed:
            logger.info("ALLOWED %s", tool_name)
            if self._on_allow is not None:
                ret = self._on_allow(tool_name, args)
                if inspect.isawaitable(ret):
                    await ret
            if not result.aggregated_result.is_current():
                late_change = deny_late_change(tool_name, call_id)

        if not result.allowed or late_change:
            denial = late_change.validation_result if late_change else result.validation_result
            reason = denial.reason or "Policy violation"
            logger.info("BLOCKED %s: %s", tool_name, reason)

            if self._on_deny is not None:
                ret = self._on_deny(tool_name, args, reason)
                if inspect.isawaitable(ret):
                    await ret

            if self._throw_on_deny:
                raise late_change or ToolCallDeniedError(tool_name, call_id, denial)

            return args, create_denial_message(call_id, tool_name, reason)

        if result.final_arguments != passed.shown:
            args = arguments.restore(args, passed.shown, result.final_arguments)
        # LangChain runs the app's callbacks before the tool. They can't change this copy.
        return copy_data(args), None


def create_denial_message(call_id: str, tool_name: str, reason: str) -> Any:
    """Tell the model that its call didn't run, and why."""
    content = f"Tool call denied by Veto: {reason}"
    try:
        from langchain_core.messages import ToolMessage
    except ImportError:
        return {"content": content, "tool_call_id": call_id}
    return ToolMessage(content=content, tool_call_id=call_id, name=tool_name, status="error")


def veto_wrap_tool_call(
    veto: "Veto",
    *,
    on_allow: Optional[Callable[..., Any]] = None,
    on_deny: Optional[Callable[..., Any]] = None,
    throw_on_deny: bool = False,
) -> VetoMiddleware:
    """
    Create a ``VetoMiddleware`` with a function call.

    What it returns can also be called as ``(request, handler)``.

    Usage::

        from veto.integrations.langchain import veto_wrap_tool_call

        agent = create_agent(
            model="openai:gpt-4o",
            tools=[search_tool],
            middleware=[veto_wrap_tool_call(veto)],
        )
    """
    return VetoMiddleware(
        veto, on_allow=on_allow, on_deny=on_deny, throw_on_deny=throw_on_deny
    )
