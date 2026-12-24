"""Checks a call with what the tool gets, and with what the model wrote."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from veto.core.interceptor import InterceptionResult
from veto.core.langchain_arguments import LangChainArguments
from veto.core.passed_arguments import WatchedArguments
from veto.types.tool import ToolCall

if TYPE_CHECKING:
    from veto.core.veto import Veto


async def check_call(
    veto: "Veto", tool_call: Any, call_id: str, arguments: LangChainArguments, wrapped_call_id: str
) -> tuple[InterceptionResult, WatchedArguments]:
    """Return Veto's answer, and the arguments it's about.

    A tool's schema can turn ``prod`` into ``env-123``, and a rule can name either
    one. So when the schema changes what the model wrote, Veto checks both, and
    the call runs only when both are allowed.
    """

    async def check(passed: WatchedArguments) -> InterceptionResult:
        call = ToolCall(id=call_id, name=tool_call["name"], arguments=passed.shown)
        return await veto.validate_tool_call(call, passed, wrapped_call_id)

    passed = arguments.watch(tool_call["args"])
    result = await check(passed)
    if result.allowed:
        written = arguments.watch_written(tool_call["args"], passed.shown, result.final_arguments)
        if written is not None and not (second := await check(written)).allowed:
            return second, written
    return result, passed
