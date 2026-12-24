"""Checks a tool call again when other middleware changed it after Veto allowed it.

LangChain runs middleware one inside the other. When ``VetoMiddleware`` comes
first, the others get the call after it: in ``HumanInTheLoopMiddleware``, a
reviewer can then change the arguments or pick another tool. So Veto passes on
copies of the agent's tools, which check any call that Veto hasn't allowed.
"""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional

from veto.core.langchain_arguments import LangChainArguments
from veto.core.passed_arguments import serialize
from veto.utils.blocking import run_blocking
from veto.utils.id import generate_tool_call_id

#: Takes a call, its tool's arguments and a ``wrapped_call_id``. Returns the arguments
#: to run the call with, and what to answer the model when the call is denied.
Check = Callable[[Any, LangChainArguments, str], Awaitable[tuple[Any, Any]]]

_WATCH = "_veto_watch"


class WatchedCall:
    """The call that Veto allowed, for the copies of the tools that may get another one."""

    def __init__(self, check: Check) -> None:
        self._check = check
        self._id = generate_tool_call_id()
        self._has_run = False
        self._tool: Any = None
        self._arguments: Any = None
        self._written: Optional[str] = None

    async def check(self, tool_call: Any, tool: Any) -> tuple[Any, Any]:
        """Return the call to run, and what to answer the model when it's denied."""
        if self._has_run:
            # The tool ran already, so what comes now is another call.
            self._id, self._has_run = generate_tool_call_id(), False
        arguments = LangChainArguments(tool)
        args, denial = await self._check(tool_call, arguments, self._id)
        if denial is None:
            self._tool, self._arguments = tool, arguments
            self._written = serialize(arguments.split(args)[0])
        return {**tool_call, "args": args}, denial

    def is_allowed(self, tool_call: Any, tool: Any) -> bool:
        return tool is self._tool and serialize(self._arguments.split(tool_call["args"])[0]) == self._written

    def start(self) -> None:
        self._has_run = True

    def pass_on(self, request: Any, tool_call: Any) -> Any:
        """Return the request for the next middleware."""
        if isinstance(request, dict):
            return {**request, "tool_call": tool_call}
        changes = {"tool_call": tool_call}
        if getattr(request, "tool", None) is not None:
            changes["tool"] = self._copy(request.tool)
        runtime: Any = getattr(request, "runtime", None)
        if isinstance(getattr(runtime, "tools", None), list):
            # A reviewer who picks another tool gets it from here.
            changes["runtime"] = _with_tools(runtime, _Copies(map(self._copy, runtime.tools), runtime.tools))
        return request.override(**changes)

    def _copy(self, tool: Any) -> Any:
        if not hasattr(type(tool), "invoke"):
            return tool
        copied = copy.copy(tool)
        object.__setattr__(copied, "__class__", _get_watched_class(tool.__class__))
        copied.__dict__[_WATCH] = _Watch(self, tool, _list_attributes(copied))
        return copied


class _Copies(list[Any]):
    """The copies of an agent's tools."""

    def __init__(self, copies: Any, tools: list[Any]) -> None:
        super().__init__(copies)
        self.tools = tools


def _with_tools(runtime: Any, tools: list[Any]) -> Any:
    changed = copy.copy(runtime)
    object.__setattr__(changed, "tools", tools)
    return changed


def _is_tool_call(tool_input: Any) -> bool:
    return isinstance(tool_input, dict) and tool_input.get("type") == "tool_call"


def _list_attributes(tool: Any) -> dict[str, Any]:
    # Pydantic keeps private attributes in a dict of their own.
    private = getattr(tool, "__pydantic_private__", None) or {}
    return {**private, **{name: value for name, value in tool.__dict__.items() if name != _WATCH}}


@dataclass(frozen=True)
class _Watch:
    """What a copy of a tool needs to check a call."""

    call: WatchedCall
    #: The agent's own tool.
    tool: Any
    #: What the copy held when Veto made it.
    attributes: dict[str, Any]

    def __deepcopy__(self, memo: Any) -> "_Watch":
        return self

    def is_allowed(self, tool_input: Any) -> bool:
        return not _is_tool_call(tool_input) or self.call.is_allowed(tool_input, self.tool)

    async def check(self, tool_call: Any) -> tuple[Any, Any]:
        written, added = LangChainArguments(self.tool).split(tool_call["args"])
        checked, denial = await self.call.check({**tool_call, "name": self.tool.name, "args": written}, self.tool)
        return {**checked, "args": {**checked["args"], **added}}, denial

    def is_unchanged(self, copied: Any) -> bool:
        """Whether no other middleware changed this copy, such as its tags. Then the agent's own tool can run."""
        now = _list_attributes(copied)
        return all(now.get(name) is value for name, value in self.attributes.items())

    def start(self, tool_input: Any) -> Any:
        """Return what to run the tool with. In LangGraph's runtime, it finds the agent's own tools again."""
        self.call.start()
        if not _is_tool_call(tool_input):
            return tool_input
        args = {
            name: _with_tools(value, value.tools.tools) if isinstance(getattr(value, "tools", None), _Copies) else value
            for name, value in tool_input["args"].items()
        }
        return {**tool_input, "args": args}


class _Watched:
    """Comes before a tool's own class in a copy of the tool."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Keep the hook of the tool's class from running, because an app may register its tools there."""

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        """The same for Pydantic's hook."""

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        watch: _Watch = self.__dict__[_WATCH]
        if not watch.is_allowed(input):
            input, denial = run_blocking(watch.check(input))
            if denial is not None:
                return denial
        tool: Any = watch.tool if watch.is_unchanged(self) else super()
        return tool.invoke(watch.start(input), config, **kwargs)

    async def ainvoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:
        watch: _Watch = self.__dict__[_WATCH]
        if not watch.is_allowed(input):
            input, denial = await watch.check(input)
            if denial is not None:
                return denial
        tool: Any = watch.tool if watch.is_unchanged(self) else super()
        return await tool.ainvoke(watch.start(input), config, **kwargs)


@lru_cache
def _get_watched_class(kind: Any) -> Any:
    if issubclass(kind, _Watched):
        return kind
    names = {"__module__": kind.__module__, "__qualname__": kind.__qualname__}
    return type(kind)(kind.__name__, (_Watched, kind), names)
