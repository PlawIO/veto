"""
Puts a check in front of the functions that run a tool.

Agent frameworks call different functions on a tool, and each puts the
arguments in its own place. A rule about an argument only matches when Veto
checks the function the framework really calls, and reads the arguments from
where that framework puts them.

Where a framework converts the arguments first, such as turning the text
"12000" into a number, the check comes after that. Rules then see what the tool
gets, under the names in the tool's own function.
"""

from __future__ import annotations

import copy
import dis
import functools
import inspect
import json
import logging
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Iterator, Mapping
from contextlib import aclosing, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, time, timedelta
from enum import Enum
from numbers import Number
from pathlib import PurePath
from types import CodeType
from typing import Any, Optional, TypeVar, get_type_hints
from uuid import UUID

from veto.core.langchain_arguments import LangChainArguments
from veto.core.passed_arguments import PassedArguments, WatchedArguments, serialize
from veto.utils.blocking import run_blocking
from veto.utils.id import generate_tool_call_id
from veto.utils.plain import to_plain

T = TypeVar("T")
Function = Callable[..., Any]
Arguments = dict[str, Any]
PassedOn = tuple[tuple[Any, ...], dict[str, Any]]
_NOTHING: Any = object()


@dataclass(frozen=True)
class ApprovedCall:
    """The arguments to run the tool with."""

    arguments: Arguments
    #: Raises when the program changed the arguments after the check.
    confirm: Callable[[], None]


#: Returns the call to run, or raises when it isn't allowed. The text is the same ID for every check of one call.
Approve = Callable[[Arguments, PassedArguments, str], Awaitable[ApprovedCall]]
#: Returns what the tool may give back, or raises when an output rule blocks it.
Release = Callable[[Any], Any]


class UncheckableToolError(ValueError):
    """Veto can't put a check in front of a tool."""

    def __init__(self, message: str, *, runs_here: bool) -> None:
        super().__init__(message)
        #: False for a tool that only describes one, or that a provider runs on its own servers.
        self.runs_here = runs_here


@dataclass(frozen=True)
class _Call:
    arguments: Arguments
    #: What to pass the function once a validator has changed the arguments.
    pass_on: Callable[[Arguments], PassedOn]
    #: Whether only the function that this one goes on to takes an argument.
    is_for_next: Callable[[str], bool] = lambda name: False
    #: The arguments without what a framework fills in, which may be new each time, such as an ID or the time.
    given: Optional[Arguments] = None


_Read = Callable[[tuple[Any, ...], dict[str, Any]], _Call]
_Checked = Callable[..., Function]


class _PassedCall:
    """A call to a tool, whose arguments the program may change while Veto checks them."""

    def __init__(self, read: _Read, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        self._read = functools.partial(read, args, kwargs)
        self.read_again()

    @staticmethod
    def _describe(call: _Call) -> Optional[str]:
        return serialize(call.arguments if call.given is None else call.given)

    def have_changed(self) -> bool:
        return self._describe(self._read()) != self._text

    def read_again(self) -> Arguments:
        self.call = self._read()
        self._text = self._describe(self.call)
        return self.call.arguments

    def find_problem(self, final: Arguments) -> Optional[str]:
        return None


@dataclass
class _RunningCall:
    """An approved call. That also covers the next function of the tool, as when __call__() goes on to run()."""

    tool: object
    arguments: Arguments
    wrapped_call_id: str
    #: The functions of the tool that it went through so far. A function that runs again gets a new call.
    functions: tuple[Function, ...]
    is_used: bool = False
    #: Whether it went on to another function yet. Whatever the tool calls after that is a new call.
    went_on: bool = False
    confirm: Callable[[], None] = lambda: None


_running_call: ContextVar[Optional[_RunningCall]] = ContextVar("veto_running_call", default=None)


@contextmanager
def _while_running(call: _RunningCall) -> Iterator[None]:
    before = _running_call.get()
    _running_call.set(call)
    try:
        yield
    finally:
        _running_call.set(before)


#: What the model wrote for one call of a LangChain tool, when the tool's function gets something else.
_WatchWritten = Callable[[Arguments, Arguments], Optional[WatchedArguments]]
#: The same for every tool that is running.
_Written = dict[object, _WatchWritten]
_written: ContextVar[_Written] = ContextVar("veto_written")


@contextmanager
def _while_keeping(written: _Written) -> Iterator[None]:
    before = _written.get({})
    _written.set(written)
    try:
        yield
    finally:
        _written.set(before)


def _keep_while_reading(result: Any, written: _Written) -> Any:
    """Keep what the model wrote for a result that the tool only works out once the program reads it."""

    def read() -> Generator[Any, Any, Any]:
        sent = None
        with closing(result) as items:
            while True:
                with _while_keeping(written):
                    try:
                        item = items.send(sent)
                    except StopIteration as end:
                        return end.value
                sent = yield item

    async def read_async() -> AsyncIterator[Any]:
        async with aclosing(result) as items:
            while True:
                with _while_keeping(written):
                    try:
                        item = await anext(items)
                    except StopAsyncIteration:
                        return
                yield item

    async def wait() -> Any:
        with _while_keeping(written):
            return await result

    if inspect.isgenerator(result):
        return read()
    if inspect.isasyncgen(result):
        return read_async()
    return wait() if inspect.isawaitable(result) else result


def _find_outer_call(tool: Optional[object], function: Function) -> Optional[_RunningCall]:
    """Return the running call when it goes on to this function of the tool."""
    call = _running_call.get()
    return call if call is not None and call.tool is tool and function not in call.functions else None


#: What frameworks pass a function besides the arguments the model wrote.
_FRAMEWORK_VALUE = re.compile(
    r"\b(RunnableConfig|ToolRuntime|RunContext|RunContextWrapper|ToolContext|CancellationToken"
    r"|\w*Callback(Manager|Handler)\w*|InjectedToolCallId|(google\.adk|mcp)\.\S*Context)\b"
)


def _is_framework_value(parameter: inspect.Parameter, value: Any) -> bool:
    kinds = (f"{kind.__module__}.{kind.__qualname__}" for kind in type(value).__mro__)
    return any(_FRAMEWORK_VALUE.search(text) for text in (str(parameter.annotation), *kinds))


def _keep_unchanged(passed: Mapping[str, Any], plain: Arguments, final: Arguments) -> Arguments:
    """Use what the framework passed for every argument that no validator changed."""
    return {
        name: passed[name] if name in passed and name in plain and plain[name] == value else value
        for name, value in final.items()
    }


def _show(passed: Any, langchain: Optional[LangChainArguments]) -> Any:
    """Return the arguments as rules see them."""
    return langchain.show(passed) if langchain else to_plain(passed)


def _list_given(passed: Any, langchain: Optional[LangChainArguments]) -> Optional[Arguments]:
    return langchain.show_given(passed) if langchain else None


def _list_fields(item: Any) -> dict[str, Any]:
    """Return the types of the fields of a model or dataclass. Anything else has none."""
    kind = type(item)
    if not is_dataclass(kind):
        return {name: field.annotation for name, field in getattr(kind, "model_fields", {}).items()}
    try:
        types = get_type_hints(kind)
    except Exception:
        # It mentions a type that only exists for type checkers.
        types = {}
    return {field.name: types.get(field.name) for field in fields(kind)}


def _change_fields(value: dict[str, Any], before: Any) -> Any:
    """Copy a model or dataclass and set only what a validator changed.

    Its schema doesn't run again, because it could convert the other fields once
    more, such as dollars into cents. Returns _NOTHING when setting fields isn't enough.
    """
    types, plain = _list_fields(before), to_plain(before)
    names = dict(zip(to_plain(before, by_alias=True), plain)) if types else {}
    if not types or {names.get(key, key) for key in value} != plain.keys():
        return _NOTHING

    changed = {}
    for key, item in value.items():
        name = names.get(key, key)
        if item != plain[name]:
            changed[name] = _find_type(item, getattr(before, name), types[name]) if name in types else _NOTHING
    if any(item is _NOTHING for item in changed.values()):
        return _NOTHING
    if hasattr(before, "model_copy"):
        return before.model_copy(update=changed)
    copied = copy.copy(before)
    for name, item in changed.items():
        object.__setattr__(copied, name, item)
    return copied


def _put_back(value: Any, before: Any) -> Any:
    """Use what the framework passed for every part of ``value`` that no validator changed."""
    plain = to_plain(before)
    if value == plain:
        return before
    if isinstance(value, dict):
        copied = _change_fields(value, before)
        if copied is not _NOTHING:
            return copied
        parts = before if isinstance(before, Mapping) else {name: getattr(before, name, _NOTHING) for name in value}
        return {
            name: item if parts.get(name, _NOTHING) is _NOTHING else _put_back(item, parts[name])
            for name, item in value.items()
        }
    if isinstance(value, list) and isinstance(before, (list, tuple)):
        if len(value) == len(before):
            return [*map(_put_back, value, before)]
        return [before[plain.index(item)] if item in plain else item for item in value]
    return value


def _read_as(value: Any, kind: Any) -> Any:
    """Return a value as a type that the tool expects, or _NOTHING when it isn't one.

    Rules saw what the tool's schema made of a value. A type that would convert it
    once more doesn't fit either.
    """
    # Pydantic before 2.11 doesn't know these options.
    for options in ({"by_alias": True, "by_name": True}, {}):
        try:
            schema = sys.modules["pydantic"].TypeAdapter(kind)
            read = schema.validate_python(value, **options)
            plain = to_plain(read)
            if plain == to_plain(value) or to_plain(schema.validate_python(plain, **options)) == plain:
                return read
        except Exception:
            continue
    return _NOTHING


def _find_type(value: Any, before: Any, annotation: Any) -> Any:
    """Turn a changed value into what the tool expects, such as a Pydantic model, or return _NOTHING."""
    changed = _put_back(value, before)
    if _list_fields(before) and type(changed) is type(before):
        return changed
    read = [item for kind in (annotation, type(before)) if (item := _read_as(changed, kind)) is not _NOTHING]
    return next((item for item in read if item is not changed), changed if read else _NOTHING)


def _restore_type(value: Any, before: Any, annotation: Any) -> Any:
    """Turn a changed value into what the tool expects, or return it as it is when it can't be that."""
    if to_plain(before) is before or (isinstance(before, (dict, list)) and to_plain(before) == before):
        return value
    restored = _find_type(value, before, annotation)
    return value if restored is _NOTHING else restored


def _restore(
    passed: Mapping[str, Any],
    plain: Arguments,
    final: Arguments,
    langchain: Optional[LangChainArguments],
    parameters: Optional[Mapping[str, inspect.Parameter]] = None,
) -> Arguments:
    """Return the arguments to pass on. ``parameters`` are those of the tool's function, when it gets them directly."""
    values = langchain.restore(passed, plain, final) if langchain else _keep_unchanged(passed, plain, final)
    parameters = parameters or {}
    for name in values.keys() & passed.keys() & parameters.keys():
        value = values[name]
        if value is not passed[name] and any(value is item for item in final.values()):
            values[name] = _restore_type(value, passed[name], parameters[name].annotation)
    return values


def _is_model(kind: Any) -> bool:
    kind = getattr(kind, "__origin__", kind) if hasattr(kind, "__metadata__") else kind
    is_typed_dict = hasattr(kind, "__required_keys__")
    return isinstance(kind, type) and (hasattr(kind, "model_fields") or is_dataclass(kind) or is_typed_dict)


def _show_fields(call: _Call, name: str, model: Any) -> _Call:
    """Also show the fields of a function's only argument by themselves.

    Pydantic AI has the agent write them that way when the argument is a model.
    """
    fields = call.arguments.get(name)
    if not isinstance(fields, dict):
        return call
    by_alias = to_plain(model, by_alias=True)
    stands_for = {**dict(zip(by_alias, fields)), **{field: field for field in fields}}
    stands_for.pop(name, None)
    shown = {**by_alias, **fields, **call.arguments}

    def pass_on(final: Arguments) -> PassedOn:
        value = final.get(name, fields)
        left = stands_for.keys() & final.keys()
        if isinstance(value, dict) and left:
            removed = {*stands_for.values()} - {stands_for[key] for key in left}
            changed = {stands_for[key]: final[key] for key in left if final[key] != shown[key]}
            value = {**{field: item for field, item in value.items() if field not in removed}, **changed}
        others = {key: item for key, item in final.items() if key not in stands_for}
        return call.pass_on({**others, name: value})

    return _Call(shown, pass_on, call.is_for_next, call.given)


def _without_names(
    args: tuple[Any, ...], kwargs: dict[str, Any], langchain: Optional[LangChainArguments] = None
) -> _Call:
    """Read a call to a function whose parameters Python can't tell us."""
    passed = {**kwargs, "args": args} if args else kwargs
    plain = _show(passed, langchain)

    def pass_on(final: Arguments) -> PassedOn:
        values = _restore(passed, plain, final, langchain)
        return tuple(values.pop("args", ())) if args else (), values

    return _Call(plain, pass_on, given=_list_given(passed, langchain))


def _get_signature(function: Function) -> Optional[inspect.Signature]:
    # The first one fails when a function mentions a type that only exists for type checkers.
    for reads_text in (True, False):
        try:
            return inspect.signature(function, eval_str=reads_text)
        except Exception:
            continue
    return None


def _by_name(
    signature: Optional[inspect.Signature],
    langchain: Optional[LangChainArguments] = None,
    defaults: bool = True,
    is_plain_function: bool = True,
) -> _Read:
    """Read the arguments of a function that takes each one separately."""
    if signature is None:
        return functools.partial(_without_names, langchain=langchain)

    parameters = signature.parameters
    collects_names = {name for name, item in parameters.items() if item.kind is item.VAR_KEYWORD}
    own = [name for name, item in parameters.items() if not _is_framework_value(item, None)]
    only_model = own[0] if len(own) == 1 and _is_model(parameters[own[0]].annotation) else None

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        try:
            bound = signature.bind_partial(*args, **kwargs)
        except TypeError:
            return _without_names(args, kwargs, langchain)
        if defaults:
            bound.apply_defaults()

        passed: Arguments = {}
        for name, value in bound.arguments.items():
            if name in collects_names:
                passed.update(value)
            elif parameters[name].kind is inspect.Parameter.VAR_POSITIONAL:
                if value:
                    passed[name] = value
            elif not _is_framework_value(parameters[name], value):
                passed[name] = value
        plain = _show(passed, langchain)

        def pass_on(final: Arguments) -> PassedOn:
            values = _restore(passed, plain, final, langchain, parameters)
            for name in (*collects_names, *(name for name in passed if name not in values)):
                bound.arguments.pop(name, None)
            named = parameters.keys() - collects_names
            bound.arguments.update({name: value for name, value in values.items() if name in named})
            added = {name: value for name, value in values.items() if name not in named}
            return bound.args, {**bound.kwargs, **added}

        call = _Call(plain, pass_on, given=_list_given(passed, langchain))
        if is_plain_function and only_model is not None and only_model in passed and "pydantic_ai" in sys.modules:
            return _show_fields(call, only_model, passed[only_model])
        return call

    return read


def _refill(
    holder: Any,
    plain: Arguments,
    final: Arguments,
    langchain: Optional[LangChainArguments],
    parameters: Optional[Mapping[str, inspect.Parameter]],
) -> Any:
    if isinstance(holder, Mapping):
        return _restore(holder, plain, final, langchain, parameters)
    if not _list_fields(holder):
        return type(holder)(**final)
    restored = _find_type(final, holder, type(holder))
    if restored is _NOTHING:
        raise ValueError(f"A validator returned arguments that don't fit {type(holder).__name__}, so nothing ran.")
    return restored


def _in_one(
    parameter: str,
    langchain: Optional[LangChainArguments] = None,
    parameters: Optional[Mapping[str, inspect.Parameter]] = None,
) -> _Read:
    """Read the arguments of a function that takes them all as one dict or model."""

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        holder = args[0] if args else kwargs.get(parameter)
        plain = _show(holder, langchain)
        if not isinstance(plain, dict):
            return _without_names(args, kwargs, langchain)

        def pass_on(final: Arguments) -> PassedOn:
            value = _refill(holder, plain, final, langchain, parameters)
            return ((value, *args[1:]), kwargs) if args else ((), {**kwargs, parameter: value})

        return _Call(plain, pass_on, given=_list_given(holder, langchain))

    return read


def _in_tool_call(
    signature: Optional[inspect.Signature], langchain: Optional[LangChainArguments] = None
) -> _Read:
    """Read the arguments of invoke(), which gets either the arguments or the model's whole tool call."""
    own = _of_custom_tool(signature, langchain)

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        call = args[0] if args else None
        if not (
            isinstance(call, Mapping)
            and call.get("type") == "tool_call"
            and isinstance(call.get("args"), Mapping)
        ):
            return own(args, kwargs)

        inner = _in_one("args", langchain)((call["args"],), {})

        def pass_on(final: Arguments) -> PassedOn:
            return ({**call, "args": inner.pass_on(final)[0][0]}, *args[1:]), kwargs

        return _Call(inner.arguments, pass_on, given=inner.given)

    return read


def _of_custom_tool(
    signature: Optional[inspect.Signature], langchain: Optional[LangChainArguments] = None
) -> _Read:
    """Read the arguments of a function that no framework told us about.

    It may take each argument separately, or a dict of them as handler(args) and
    handler(args, context) do.
    """
    parameters = list(signature.parameters.values()) if signature else []
    takes_first = bool(parameters) and parameters[0].kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )
    after_first = signature.replace(parameters=parameters[1:]) if signature and takes_first else signature
    each, in_dict = _by_name(signature, langchain), _in_one("args", langchain)
    others = _by_name(after_first, defaults=False)

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        if not args or not isinstance(args[0], Mapping):
            return each(args, kwargs)
        first, rest = in_dict(args[:1], {}), others(args[1:], kwargs)
        separate = rest.arguments.keys() - first.arguments.keys()

        def pass_on(final: Arguments) -> PassedOn:
            holder, _ = first.pass_on({name: value for name, value in final.items() if name not in separate})
            kept = {name: value for name, value in rest.arguments.items() if name not in separate}
            changed = {name: value for name, value in final.items() if name in separate}
            more, named = rest.pass_on({**kept, **changed})
            return (*holder, *more), named

        # The app may write to its own context while Veto checks the call.
        watched = {name: value for name, value in rest.arguments.items() if name not in ("context", "ctx")}
        given = {**watched, **(first.arguments if first.given is None else first.given)}
        return _Call({**rest.arguments, **first.arguments}, pass_on, given=given)

    return read


def _is_async(function: Function) -> bool:
    return inspect.iscoroutinefunction(function) or inspect.iscoroutinefunction(
        getattr(type(function), "__call__", None)
    )


def check_function(
    function: Function,
    read: _Read,
    approve: Approve,
    release: Release,
    awaited: bool = False,
    tool: object = None,
) -> Function:
    """Return a function that only runs ``function`` after ``approve`` lets the call through.

    The checked functions of one tool get the same ``tool``, so that a call that
    goes from one to the next is only checked again when its arguments changed.
    """

    async def approved(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[PassedOn, _RunningCall]:
        written = _written.get({})
        checked = await check(args, kwargs, written.get(tool))
        # Only now, so that a second try after a refusal is checked the same way. What the tool calls next is another call.
        written.pop(tool, None)
        return checked

    async def check(
        args: tuple[Any, ...], kwargs: dict[str, Any], watch_written: Optional[_WatchWritten]
    ) -> tuple[PassedOn, _RunningCall]:
        passed = _PassedCall(read, args, kwargs)
        outer = _find_outer_call(tool, function)
        is_same_call = outer is not None and not outer.went_on
        call_id = outer.wrapped_call_id if outer and is_same_call else generate_tool_call_id()
        functions = (*outer.functions, function) if outer and is_same_call else (function,)
        running = functools.partial(_RunningCall, tool, wrapped_call_id=call_id, functions=functions)
        if outer is not None:
            outer.went_on = True
            if not outer.is_used and outer.arguments == passed.call.arguments:
                outer.is_used = True
                return (args, kwargs), running(passed.call.arguments)
        answer = await approve(passed.call.arguments, passed, call_id)
        # What was checked last, when the program changed the arguments in the meantime.
        call = passed.call
        plain, final = call.arguments, answer.arguments
        written = watch_written(plain, final) if watch_written else None
        already_seen = outer.arguments if outer and is_same_call else None
        if written is not None and written.shown != already_seen:
            await approve(written.shown, written, call_id)
            answer.confirm()
        if final == plain:
            return (args, kwargs), running(final, confirm=answer.confirm)
        own = {name: value for name, value in final.items() if not call.is_for_next(name)}
        # The next function has to be checked again, so that it gets what a validator changed for it.
        has_more = any(name not in plain or plain[name] != final[name] for name in final.keys() - own.keys())
        return call.pass_on(own), running(final, is_used=has_more, confirm=answer.confirm)

    def approved_while_blocking(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[PassedOn, _RunningCall]:
        passed_on, call = run_blocking(approved(args, kwargs))
        # Another thread may have changed the arguments before this one went on.
        call.confirm()
        return passed_on, call

    if awaited or _is_async(function):

        @functools.wraps(function)
        async def run_async(*args: Any, **kwargs: Any) -> Any:
            (args, kwargs), call = await approved(args, kwargs)
            with _while_running(call):
                result = function(*args, **kwargs)
                return release(await result if inspect.isawaitable(result) else result)

        return run_async

    if inspect.isasyncgenfunction(function):

        @functools.wraps(function)
        async def stream(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            (args, kwargs), call = await approved(args, kwargs)
            async with aclosing(function(*args, **kwargs)) as items:
                while True:
                    with _while_running(call):
                        try:
                            item = await anext(items)
                        except StopAsyncIteration:
                            return
                    yield release(item)

        return stream

    if inspect.isgeneratorfunction(function):

        @functools.wraps(function)
        def generate(*args: Any, **kwargs: Any) -> Iterator[Any]:
            (args, kwargs), call = approved_while_blocking(args, kwargs)
            items = function(*args, **kwargs)
            while True:
                with _while_running(call):
                    try:
                        item = next(items)
                    except StopIteration:
                        return
                yield release(item)

        return generate

    @functools.wraps(function)
    def run(*args: Any, **kwargs: Any) -> Any:
        (args, kwargs), call = approved_while_blocking(args, kwargs)
        with _while_running(call):
            result = function(*args, **kwargs)
        if not inspect.isawaitable(result):
            return release(result)

        async def finish() -> Any:
            try:
                # The tool only starts now, which may be long after the call.
                call.confirm()
            except Exception:
                if inspect.iscoroutine(result):
                    result.close()
                raise
            with _while_running(call):
                return release(await result)

        return finish()

    return run


def check_named_function(function: Function, approve: Approve, release: Release) -> Function:
    """Check a function that takes each argument separately."""
    return check_function(function, _by_name(_get_signature(function)), approve, release, tool=object())


def _is_own(tool: Any, name: str, *framework: str) -> bool:
    """Say whether the tool's author wrote this function, rather than the framework."""
    if name in getattr(tool, "__dict__", {}):
        return True
    owner = next((kind for kind in type(tool).__mro__ if name in vars(kind)), None)
    return owner is not None and not owner.__module__.startswith(framework)


def _get_functions(tool: Any, *names: str) -> dict[str, Function]:
    found = {name: getattr(tool, name, None) for name in names}
    return {name: function for name, function in found.items() if callable(function)}


def _parse_json(text: str) -> Any:
    try:
        return json.loads(text) if text else {}
    except ValueError:
        return text


def _convert_like_openai_agents(tool: Any) -> Callable[[Arguments], Arguments]:
    """Turn the model's JSON into the values that OpenAI Agents passes the function."""
    function = getattr(tool, "__wrapped__", None)
    describe = getattr(sys.modules.get("agents.function_schema"), "function_schema", None)
    try:
        model = describe(function, strict_json_schema=False).params_pydantic_model  # type: ignore[misc]
    except Exception:
        return lambda arguments: arguments

    def convert(arguments: Arguments) -> Arguments:
        try:
            values = model(**arguments)
        except Exception:
            # OpenAI Agents refuses these itself, before the function runs.
            return arguments
        return {**arguments, **{name: getattr(values, name) for name in type(values).model_fields}}

    return convert


def _for_openai_agents(tool: Any, checked: _Checked) -> dict[str, Any]:
    convert = _convert_like_openai_agents(tool)

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        text = args[1] if len(args) > 1 else kwargs.get("input")
        written = _parse_json(text) if isinstance(text, str) else None
        if not isinstance(written, dict):
            return _without_names(args, kwargs)
        plain = to_plain(convert(written))

        def pass_on(final: Arguments) -> PassedOn:
            changed = {name: value for name, value in final.items() if name not in plain or plain[name] != value}
            kept = {name: value for name, value in written.items() if name in final}
            passed = json.dumps({**kept, **changed}, default=str)
            if len(args) > 1:
                return (args[0], passed, *args[2:]), kwargs
            return args, {**kwargs, "input": passed}

        return _Call(plain, pass_on, given=written)

    return {
        name: checked(function, read) for name, function in _get_functions(tool, "on_invoke_tool").items()
    }


def _in_pydantic_ai(schema: Any) -> _Read:
    signature = _get_signature(schema.function)
    in_one = _in_one("args_dict", parameters=signature.parameters if signature else None)
    name = getattr(schema, "single_arg_name", None)

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        call, passed = in_one(args, kwargs), args[0] if args else kwargs.get("args_dict")
        if name is None or not isinstance(passed, Mapping) or name not in passed:
            return call
        return _show_fields(call, name, passed[name])

    return read


def _for_pydantic_ai(tool: Any, checked: _Checked) -> dict[str, Any]:
    replaced: dict[str, Any] = {
        name: checked(function, _by_name(_get_signature(function)))
        for name, function in _get_functions(tool, "function").items()
    }
    schema = getattr(tool, "function_schema", None)
    if schema is not None:
        # Agents call the function through this object.
        replaced["function_schema"] = copy.copy(schema)
        replaced["function_schema"].call = checked(schema.call, _in_pydantic_ai(schema))
    return replaced


def _for_autogen(tool: Any, checked: _Checked) -> dict[str, Any]:
    functions = _get_functions(tool, "run", "run_stream")
    return {name: checked(function, _in_one("args")) for name, function in functions.items()}


def _for_google_adk(tool: Any, checked: _Checked) -> dict[str, Any]:
    replaced = {}
    for name, function in _get_functions(tool, "func").items():
        replaced[name] = checked(
            _run_like_google_adk(tool, function), _by_name(_get_signature(function), is_plain_function=False)
        )
    if not replaced or _is_own(
        tool, "run_async", "google.adk.tools.base_tool", "google.adk.tools.function_tool"
    ):
        for name, function in _get_functions(tool, "run_async").items():
            replaced[name] = checked(function, _in_one("args"))
    return replaced


def _run_like_google_adk(tool: Any, function: Function) -> Function:
    """Let ADK run the function, which it may do in its own threads.

    ADK awaits an async function, so a check that waits for a server or for
    someone's approval doesn't hold up the agent's event loop.
    """
    if inspect.isasyncgenfunction(function) or inspect.isgeneratorfunction(function):
        return function
    invoke = getattr(tool, "_invoke_callable", None)

    @functools.wraps(function)
    async def run(*args: Any, **kwargs: Any) -> Any:
        if invoke is not None and not args:
            return await invoke(function, kwargs)
        result = function(*args, **kwargs)
        return await result if inspect.isawaitable(result) else result

    return run


def _for_claude(tool: Any, checked: _Checked) -> dict[str, Any]:
    replaced: dict[str, Any] = {
        name: checked(function, _by_name(_get_signature(function), is_plain_function=False))
        for name, function in _get_functions(tool, "func").items()
    }
    if replaced and hasattr(tool, "_func_with_validate") and not _is_own(tool, "call", "anthropic.lib.tools."):
        try:
            # call() converts the arguments with this, and then runs the function inside it.
            replaced["_func_with_validate"] = sys.modules["pydantic"].validate_call(replaced["func"])
            return replaced
        except Exception:
            pass
    for name, function in _get_functions(tool, "call").items():
        replaced[name] = checked(function, _in_one("input"))
    return replaced


def _of_one_value(signature: Optional[inspect.Signature], own: LangChainArguments, model: LangChainArguments) -> _Read:
    """Read a call from LangChain's Tool, which passes its only value on by position.

    Rules see that value under the function's name for it and under the model's.
    """
    by_name = _by_name(signature, own, is_plain_function=False)

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        if model.value_key is None or len(args) != 1:
            return by_name(args, kwargs)
        passed, rest = {model.value_key: args[0]}, by_name((), kwargs)
        plain = model.show(passed)

        def pass_on(final: Arguments) -> PassedOn:
            value = model.restore(passed, plain, {name: item for name, item in final.items() if name in plain})
            _, named = rest.pass_on({name: item for name, item in final.items() if name not in plain})
            return tuple(value.values()), named

        return _Call({**rest.arguments, **plain}, pass_on)

    return read


def _for_langchain(tool: Any, checked: _Checked) -> dict[str, Any]:
    own, model = LangChainArguments(tool, for_model=False), LangChainArguments(tool)
    names = ["func", "coroutine"]
    names += [name for name in ("_run", "_arun") if _is_own(tool, name, "langchain_core.tools.")]
    return {
        name: checked(function, _of_one_value(_get_signature(function), own, model))
        for name, function in _get_functions(tool, *names).items()
    }


_READ_WRITTEN = "_veto_read_written"


def _read_written(tool: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Written:
    # LangChain's configurable_fields() makes a new tool from the class of the wrapped one, without this function.
    read = tool.__dict__.get(_READ_WRITTEN, lambda written: {})
    # A tool's own run() may take something else than tool_input.
    return {**_written.get({}), **read(args[0] if args else kwargs.get("tool_input"))}


class _KeepsWritten:
    """Comes before the class of a wrapped LangChain tool, and keeps what the model wrote.

    LangChain converts that in run() and arun(), so the tool's function never gets it.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Keep the hook of the tool's class from running, because an app may register its tools there."""

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        """The same for Pydantic's hook."""

    def run(self, *args: Any, **kwargs: Any) -> Any:
        tool: Any = super()
        written = _read_written(self, args, kwargs)
        with _while_keeping(written):
            return _keep_while_reading(tool.run(*args, **kwargs), written)

    async def arun(self, *args: Any, **kwargs: Any) -> Any:
        tool: Any = super()
        written = _read_written(self, args, kwargs)
        with _while_keeping(written):
            return _keep_while_reading(await tool.arun(*args, **kwargs), written)


def _arun_without_waiting(self: Any, *args: Any, **kwargs: Any) -> Any:
    written = _read_written(self, args, kwargs)
    with _while_keeping(written):
        return _keep_while_reading(super(_KeepsWritten, self).arun(*args, **kwargs), written)


@functools.lru_cache
def _get_keeping_class(kind: Any) -> Any:
    if issubclass(kind, _KeepsWritten):
        return kind
    names = {"__module__": kind.__module__, "__qualname__": kind.__qualname__}
    if not inspect.iscoroutinefunction(kind.arun):
        # The app may use what it returns without waiting for it.
        names["arun"] = _arun_without_waiting
    return type(kind)(kind.__name__, (_KeepsWritten, kind), names)


def _keep_written(tool: Any, identity: object, arguments: LangChainArguments) -> None:
    """Have a copy of a LangChain tool keep what the model wrote until its function is checked."""
    # Another Veto may have wrapped the tool before.
    read_for_others = tool.__dict__.get(_READ_WRITTEN, lambda written: {})

    def read(written: Any) -> _Written:
        # The program or a callback may change the original before the check.
        given = arguments.show_given(written)
        return {
            **read_for_others(written),
            identity: functools.partial(arguments.watch_written, given, keep_rest=True),
        }

    object.__setattr__(tool, _READ_WRITTEN, read)
    object.__setattr__(tool, "__class__", _get_keeping_class(tool.__class__))


def _by_schema(tool: Any, signature: Optional[inspect.Signature]) -> _Read:
    """Name the values that a function takes as *args after the fields in the tool's schema."""
    by_name = _by_name(signature, is_plain_function=False)
    parameters = [*signature.parameters.values()] if signature else []
    if not parameters or parameters[0].kind is not inspect.Parameter.VAR_POSITIONAL:
        return by_name
    fields = [*getattr(getattr(tool, "args_schema", None), "model_fields", ())]
    taken = {item.name for item in parameters}

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        names = fields[: len(args)]
        if not names or (taken | kwargs.keys()) & {*names}:
            return by_name(args, kwargs)
        named = [inspect.Parameter(name, inspect.Parameter.POSITIONAL_ONLY) for name in names]
        return _by_name(inspect.Signature([*named, *parameters]), is_plain_function=False)(args, kwargs)

    return read


def _for_crewai(tool: Any, checked: _Checked) -> dict[str, Any]:
    framework = ("crewai.tools.base_tool", "crewai.tools.structured_tool")
    names = ["func"]
    names += [name for name in ("_run", "_arun") if _is_own(tool, name, *framework)]
    return {
        name: checked(function, _by_schema(tool, _get_signature(function)))
        for name, function in _get_functions(tool, *names).items()
    }


#: Whichever of these a tool had first is the one Veto has always checked, and callers have to await it.
_AWAITED = ("func", "handler", "run", "execute", "call", "_call")
_AS_WRITTEN = (
    "function", "coroutine", "_run", "_arun", "arun", "acall", "aexecute", "invoke", "ainvoke", "__call__"
)
#: Other functions that run a tool which also has one of those, such as run_sync() or astream().
_ALSO_RUNS = re.compile(
    r"(a|async_|sync_)?(run|call|execute|invoke|stream|batch|forward|fn)(_(sync|async|stream|json|batch|tool))*"
)


def _list_other_functions(tool: Any) -> set[str]:
    names = [
        name
        for name in dir(tool)
        if _ALSO_RUNS.fullmatch(name) and not isinstance(inspect.getattr_static(tool, name, None), property)
    ]
    return {*_get_functions(tool, *names, "__call__")}


def _read_before(next_function: inspect.Signature, read: _Read) -> _Read:
    """Read a call that goes on to the next function, with the defaults of that one, as when it's called itself."""
    parameters = next_function.parameters
    takes_any = any(item.kind is item.VAR_KEYWORD for item in parameters.values())
    defaults = {
        name: to_plain(item.default)
        for name, item in parameters.items()
        if item.default is not item.empty and not _is_framework_value(item, item.default)
    }

    def read_all(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        call = read(args, kwargs)
        own = call.arguments
        has_same_names = own.keys() <= parameters.keys()
        return _Call(
            {**defaults, **own} if has_same_names else own,
            call.pass_on,
            lambda name: name not in own and (takes_any or name in parameters),
            call.given,
        )

    return read_all


def _read_other(
    name: str,
    function: Function,
    langchain: Optional[LangChainArguments] = None,
    next_name: Optional[str] = None,
    next_function: Optional[inspect.Signature] = None,
) -> _Read:
    if name in ("run_json", "run_json_stream"):
        return _in_one("args")
    if next_name not in _list_names(getattr(inspect.unwrap(function), "__code__", None)):
        next_function = None
    signature = _get_signature(function)
    if next_function and signature and all(
        item.kind in (item.VAR_POSITIONAL, item.VAR_KEYWORD) for item in signature.parameters.values()
    ):
        signature = next_function
    takes_tool_calls = name in ("invoke", "ainvoke", "stream", "astream")
    read = _in_tool_call(signature, langchain) if takes_tool_calls else _of_custom_tool(signature, langchain)
    return _read_before(next_function, read) if next_function else read


def _list_names(code: Any) -> set[str]:
    """List the functions, modules and fields that a function's code mentions."""
    if not isinstance(code, CodeType):
        return set()
    return set(code.co_names).union(*map(_list_names, code.co_consts))


def _reads_only(code: CodeType, own: str) -> bool:
    """Whether every name in the code is a field of ``own``, and so nothing from a module or of another object."""
    loaded: Any = None
    for step in dis.get_instructions(code):
        if step.opcode in dis.hasname and (step.opname not in ("LOAD_ATTR", "LOAD_METHOD") or loaded != own):
            return False
        loaded = step.argval if step.opname.startswith(("LOAD_FAST", "LOAD_DEREF")) else None
        # Python 3.13 loads two variables in one step.
        loaded = loaded[-1] if isinstance(loaded, tuple) else loaded
    return all(_reads_only(part, own) for part in code.co_consts if isinstance(part, CodeType))


def _only_calls(function: Function, names: set[str], tool: Any) -> bool:
    """Whether a function of the tool does nothing but call others of the tool, which are checked themselves."""
    plain: Any = getattr(function, "__func__", None)
    code = getattr(plain, "__code__", None)
    if code is None or code.co_freevars or getattr(function, "__self__", None) is not tool:
        return False
    defaults = (*(plain.__defaults__ or ()), *(plain.__kwdefaults__ or {}).values())
    mentioned = _list_names(code)
    return (
        bool(mentioned)
        and mentioned <= names
        and _reads_only(code, code.co_varnames[0])
        and not any(map(callable, defaults))
    )


def _check_others(
    tool: Any,
    names: set[str],
    checked: _Checked,
    checked_themselves: set[str],
    read: Callable[[str, Function], _Read] = _read_other,
) -> dict[str, Any]:
    """Check functions that may do the work themselves, or go on to another function of the wrapped tool."""
    functions = {name: getattr(tool, name) for name in names}
    return {
        name: checked(function, read(name, function))
        for name, function in functions.items()
        if not _only_calls(function, checked_themselves, tool)
    }


@contextmanager
def _without_subclass_hook(kind: Any) -> Iterator[None]:
    """Keep the app's __init_subclass__() from running, which may add the class to a list of the app's tools."""
    own = vars(kind).get("__init_subclass__")
    kind.__init_subclass__ = classmethod(lambda cls, **settings: None)
    try:
        yield
    finally:
        if own is None:
            del kind.__init_subclass__
        else:
            kind.__init_subclass__ = own


def _set_on_class(tool: Any, name: str, value: Any) -> None:
    """Give one object something that Python looks up on the class."""
    kind: Any = type(tool)
    with _without_subclass_hook(kind):
        changed = type(kind)(
            kind.__name__, (kind,), {"__module__": kind.__module__, "__qualname__": kind.__qualname__}
        )
    setattr(changed, name, value)
    object.__setattr__(tool, "__class__", changed)


def _share_fields(tool: Any, name: str, function: Function) -> Any:
    """Return an object with the same fields as the tool, except for the function called ``name``."""
    other = copy.copy(tool)
    _set_on_class(other, name, property(lambda self: function))
    object.__setattr__(other, "__dict__", tool.__dict__)
    return other


def _for_custom_tool(tool: Any, get_copy: Callable[[], Any], checked: _Checked) -> dict[str, Any]:
    usual = _get_functions(tool, *_AWAITED, *_AS_WRITTEN)
    if not usual:
        return {}
    names = {*_list_other_functions(tool), *usual}
    awaited = next((name for name in _AWAITED if name in usual), None)
    if awaited is None:
        return _check_others(get_copy(), names, checked, names)

    function, wrapped = usual[awaited], get_copy()
    signature = _get_signature(function)
    read = _of_custom_tool(signature)
    others = names - {awaited}
    expect_answer = set() if _is_async(function) else {
        name for name in others if _is_async(getattr(tool, name)) or inspect.isasyncgenfunction(getattr(tool, name))
    }
    if awaited == "func":
        expect_answer |= others & {"invoke"}

    read_other = functools.partial(_read_other, next_name=awaited, next_function=signature)
    replaced = _check_others(wrapped, others - expect_answer, checked, names, read_other)
    if expect_answer:
        # These call the awaited function the way its author wrote it, which is without await.
        caller = _share_fields(wrapped, awaited, checked(function, read))
        replaced |= _check_others(caller, expect_answer, checked, set(), read_other)
    return {**replaced, awaited: checked(function, read, awaited=True)}


_FRAMEWORKS: tuple[tuple[str, Callable[[Any, _Checked], dict[str, Any]]], ...] = (
    ("agents", _for_openai_agents),
    ("anthropic", _for_claude),
    ("autogen_core", _for_autogen),
    ("crewai", _for_crewai),
    ("google.adk", _for_google_adk),
    ("langchain_core", _for_langchain),
    ("pydantic_ai", _for_pydantic_ai),
)


def _replace_functions(
    tool: Any, get_copy: Callable[[], Any], checked: _Checked, identity: object
) -> dict[str, Any]:
    modules = [f"{kind.__module__}." for kind in type(tool).__mro__]
    for package, build in _FRAMEWORKS:
        if any(module.startswith(f"{package}.") for module in modules) and (replaced := build(tool, checked)):
            framework = (f"{package}.", "pydantic.", "veto.")
            others = {name for name in _list_other_functions(tool) if _is_own(tool, name, *framework)}
            names = others | replaced.keys()
            arguments = LangChainArguments(tool) if package == "langchain_core" else None
            read = functools.partial(_read_other, langchain=arguments)
            replaced = {**_check_others(get_copy(), others - replaced.keys(), checked, names, read), **replaced}
            if arguments is not None and hasattr(tool, "arun"):
                _keep_written(get_copy(), identity, arguments)
            return replaced
    return _for_custom_tool(tool, get_copy, checked)


def _is_function(tool: Any) -> bool:
    return inspect.isroutine(tool) or isinstance(tool, functools.partial)


def get_tool_name(tool: Any) -> Optional[str]:
    """Return the name rules know a tool by. For a plain function, that's the function's own name."""
    name = getattr(tool, "name", None)
    if _is_function(tool) and not isinstance(name, str):
        name = getattr(getattr(tool, "func", tool), "__name__", None)
    return name if isinstance(name, str) and name not in ("", "<lambda>") else None


def get_name_in_dict(tool: Any, key: str) -> str:
    """Return the name of a tool in a dict. Functions that one factory made all have the same name of their own."""
    return key if _is_function(tool) else get_tool_name(tool) or key


_LISTS = (list, tuple, set, frozenset)

#: Values with functions of their own, none of which runs a tool.
_VALUES = (str, bytes, Number, date, time, timedelta, UUID, PurePath, re.Pattern, Enum, logging.Logger)

#: Where the base classes come from whose functions only describe, convert or compare what an object holds.
_DATA_CLASSES = re.compile(
    r"abc|builtins|typing|pydantic(_core)?(\..+)?|(openai|anthropic)(\._models)?|google\.genai\._common"
)

#: What frameworks call around a tool, schemas, and functions that make or write a description. None of these runs it.
_NEVER_RUNS_IT = re.compile(
    r"on_(approval|approval_request|safety_check)|needs_approval|is_enabled"
    r"|parameters|\w*schema|model_config|from_\w+|render_signature",
    re.IGNORECASE,
)

#: Where Pydantic lists the functions of a class that check or convert its fields.
_FIELD_FUNCTIONS = (
    "validators", "field_validators", "root_validators", "model_validators", "field_serializers", "model_serializers"
)


def _list_members(value: Any) -> Iterator[tuple[str, Any]]:
    """List the fields of an object, and the functions of its class."""
    kind = value if inspect.isclass(value) else type(value)
    if kind is not value:
        yield from getattr(value, "__dict__", {}).items()
    listed = getattr(kind, "__pydantic_decorators__", None)
    field_functions = {name for group in _FIELD_FUNCTIONS for name in getattr(listed, group, ())}
    for base in kind.__mro__:
        if _DATA_CLASSES.fullmatch(base.__module__):
            continue
        for name, member in vars(base).items():
            if name in field_functions:
                continue
            if inspect.ismemberdescriptor(member):
                yield name, getattr(value, name, None)
            elif isinstance(member, (classmethod, staticmethod)):
                yield name, member.__func__
            elif not inspect.isclass(member) and (callable(member) or not hasattr(member, "__get__")):
                yield name, member


def _list_parts(value: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(value, Mapping):
        return ((str(name), item) for name, item in value.items())
    if isinstance(value, _LISTS):
        return (("", item) for item in value)
    members = ((name, member) for name, member in _list_members(value) if not name.startswith("_"))
    if inspect.isclass(value) and (issubclass(value, Enum) or hasattr(value, "model_fields")):
        # Such a class describes arguments, and may still have a function to check or show them.
        return ((name, member) for name, member in members if _ALSO_RUNS.fullmatch(name))
    return members


def _can_run(value: Any, depth: int = 3) -> bool:
    """Whether something can run here, itself or in one of its parts, such as the editor in an ApplyPatchTool."""
    if isinstance(value, _VALUES):
        return False
    if callable(value) and not inspect.isclass(value):
        return True
    return depth > 0 and any(
        _can_run(part, depth - 1) for name, part in _list_parts(value) if not _NEVER_RUNS_IT.fullmatch(name)
    )


def is_tool_set(tools: Any) -> bool:
    """Whether a dict holds tools, each under the name an app calls it by."""
    if not isinstance(tools, Mapping):
        return False
    values = [tool for tool in tools.values() if tool is not None]
    return any(map(_can_run, values)) and not any(isinstance(tool, (*_VALUES, *_LISTS)) for tool in values)


def list_tools(tools: Any) -> list[tuple[Optional[str], Any]]:
    """List tools with the names that their calls have."""
    if is_tool_set(tools):
        return [(get_name_in_dict(tool, key), tool) for key, tool in tools.items() if tool is not None]
    return [(get_tool_name(tool), tool) for tool in (tools.values() if isinstance(tools, Mapping) else tools)]


def _describe_problem(tool: Any, name: Optional[str], runs_here: bool) -> str:
    is_class, is_dict = inspect.isclass(tool), isinstance(tool, Mapping)
    label = name or (tool.__name__ if is_class else "a dict" if is_dict else f"a {type(tool).__name__}")
    if not runs_here:
        return (
            f"{label[0].upper()}{label[1:]} has no function to run, so Veto can't check it here. "
            "For MCP tools, use veto.wrap_mcp_tools(). For others, call veto.guard() before you run them."
        ) if name is None else (
            f"{label} has no function to run, so Veto can't check it here. "
            "For MCP tools, use veto.wrap_mcp_tools(). For others, call veto.guard() before you run them."
        )
    if is_class:
        return (
            f"Veto can't check {label}, because it's a class. Pass an object of it, such as {tool.__name__}(), "
            "or leave it out and call veto.guard() before you run it."
        )
    if name is None:
        return (
            f"Veto can't check {label} without a name, because rules go by name. "
            'Pass a function with a name of its own, or an object with a name such as "send_email".'
        )
    if is_dict:
        return (
            f"Veto can't check {label}, because it's a dict. "
            "Pass a function, or an object with a function named run."
        )
    return (
        f"Veto can't check {label}, because it doesn't know which function runs it. Name that function run, "
        "or leave the tool out and call veto.guard() before you run it."
    )


def _describe_type(value: Any) -> str:
    if isinstance(value, str):
        return "text"
    return "a list" if isinstance(value, (list, tuple)) else f"a {type(value).__name__}"


def describe_call_problem(tool_name: Any, arguments: Any) -> Optional[str]:
    """Say why a call can't be checked. Rules go by a tool's name and its arguments' names."""
    example = 'Call veto.guard("tool_name", {"name": value}).'
    if tool_name is None or (isinstance(tool_name, str) and not tool_name.strip()):
        return f"Veto can't check a call without a tool name. {example}"
    if not isinstance(tool_name, str):
        return (
            f"Veto can't check this call, because its tool name is {_describe_type(tool_name)} "
            f"instead of text. {example}"
        )
    if arguments is not None and not isinstance(arguments, Mapping):
        return (
            f"Veto can't check {tool_name}, because its arguments are {_describe_type(arguments)} "
            "instead of a dict. If they came as JSON text, parse it first."
        )
    return None


def wrap_tool_functions(
    tool: T,
    approve: Callable[[str, Arguments, PassedArguments, str], Awaitable[ApprovedCall]],
    release: Callable[[str, Any], Any],
    key: Optional[str] = None,
) -> T:
    """Return a copy of the tool that goes through the check, whichever function a framework calls.

    ``key`` is the name of a plain function, or of a tool that has none of its own.

    Raises:
        UncheckableToolError: If there is no function to put a check in front of.
    """
    name = get_name_in_dict(tool, key) if key is not None else get_tool_name(tool)

    identity = object()

    def checked(function: Function, read: _Read, awaited: bool = False) -> Function:
        assert name is not None
        return check_function(
            function, read, functools.partial(approve, name), functools.partial(release, name), awaited, identity
        )

    if name is not None and _is_function(tool):
        return checked(tool, _by_name(_get_signature(tool)))  # type: ignore[arg-type, return-value]

    get_copy = functools.cache(lambda: copy.copy(tool))
    try:
        can_replace = name is not None and not inspect.isclass(tool)
        replaced = _replace_functions(tool, get_copy, checked, identity) if can_replace else {}
        wrapped = get_copy() if replaced else None
        if "__call__" in replaced:
            _set_on_class(wrapped, "__call__", staticmethod(replaced.pop("__call__")))
        for attribute, value in replaced.items():
            object.__setattr__(wrapped, attribute, value)
    except Exception as error:
        raise UncheckableToolError(
            f"Veto can't check {name}, because its functions can't be replaced: {error}. "
            "Leave the tool out and call veto.guard() before you run it.",
            runs_here=True,
        ) from error
    if wrapped is None:
        runs_here = isinstance(tool, _LISTS) or _can_run(tool)
        raise UncheckableToolError(_describe_problem(tool, name, runs_here), runs_here=runs_here)
    return wrapped
