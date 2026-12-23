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
import functools
import inspect
import json
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, Optional, TypeVar

from veto.utils.blocking import run_blocking
from veto.utils.plain import to_plain

T = TypeVar("T")
Function = Callable[..., Any]
Arguments = dict[str, Any]
PassedOn = tuple[tuple[Any, ...], dict[str, Any]]

#: Returns the arguments to run the tool with, or raises when the call isn't allowed.
Approve = Callable[[Arguments], Awaitable[Arguments]]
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


_Read = Callable[[tuple[Any, ...], dict[str, Any]], _Call]
_Checked = Callable[..., Function]

#: What frameworks pass a function besides the arguments the model wrote.
_FRAMEWORK_VALUE = re.compile(
    r"\b(RunnableConfig|ToolRuntime|RunContext|RunContextWrapper|ToolContext|CancellationToken"
    r"|\w*Callback(Manager|Handler)\w*|Injected\w+|(google\.adk|mcp)\.\S*Context)\b"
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


def _without_names(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
    """Read a call to a function whose parameters Python can't tell us."""
    passed = {**kwargs, "args": args} if args else kwargs
    plain = to_plain(passed)

    def pass_on(final: Arguments) -> PassedOn:
        values = _keep_unchanged(passed, plain, final)
        return tuple(values.pop("args", ())) if args else (), values

    return _Call(plain, pass_on)


def _get_signature(function: Function) -> Optional[inspect.Signature]:
    try:
        return inspect.signature(function)
    except (TypeError, ValueError):
        return None


def _by_name(
    signature: Optional[inspect.Signature],
    skip: frozenset[str] = frozenset(),
    defaults: bool = True,
) -> _Read:
    """Read the arguments of a function that takes each one separately."""
    if signature is None:
        return _without_names

    parameters = signature.parameters
    collects_names = {name for name, item in parameters.items() if item.kind is item.VAR_KEYWORD}

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        try:
            bound = signature.bind_partial(*args, **kwargs)
        except TypeError:
            return _without_names(args, kwargs)
        if defaults:
            bound.apply_defaults()

        passed: Arguments = {}
        for name, value in bound.arguments.items():
            if name in collects_names:
                passed.update(value)
            elif parameters[name].kind is inspect.Parameter.VAR_POSITIONAL:
                if value:
                    passed[name] = value
            elif name not in skip and not _is_framework_value(parameters[name], value):
                passed[name] = value
        plain = to_plain(passed)

        def pass_on(final: Arguments) -> PassedOn:
            values = _keep_unchanged(passed, plain, final)
            for name in (*collects_names, *(name for name in passed if name not in values)):
                bound.arguments.pop(name, None)
            named = parameters.keys() - collects_names
            bound.arguments.update({name: value for name, value in values.items() if name in named})
            added = {name: value for name, value in values.items() if name not in named}
            return bound.args, {**bound.kwargs, **added}

        return _Call(plain, pass_on)

    return read


def _refill(holder: Any, plain: Arguments, final: Arguments) -> Any:
    if isinstance(holder, Mapping):
        return _keep_unchanged(holder, plain, final)
    validate = getattr(type(holder), "model_validate", None)
    return validate(final) if validate is not None else type(holder)(**final)


def _in_one(parameter: str) -> _Read:
    """Read the arguments of a function that takes them all as one dict or model."""

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        holder = args[0] if args else kwargs.get(parameter)
        plain = to_plain(holder)
        if not isinstance(plain, dict):
            return _without_names(args, kwargs)

        def pass_on(final: Arguments) -> PassedOn:
            value = _refill(holder, plain, final)
            return ((value, *args[1:]), kwargs) if args else ((), {**kwargs, parameter: value})

        return _Call(plain, pass_on)

    return read


def _in_tool_call(function: Function) -> _Read:
    """Read the arguments of invoke(), which gets either the arguments or the model's whole tool call."""
    own = _of_custom_tool(function)

    def read(args: tuple[Any, ...], kwargs: dict[str, Any]) -> _Call:
        call = args[0] if args else None
        if not (
            isinstance(call, Mapping)
            and call.get("type") == "tool_call"
            and isinstance(call.get("args"), Mapping)
        ):
            return own(args, kwargs)

        inner = _in_one("args")((call["args"],), {})

        def pass_on(final: Arguments) -> PassedOn:
            return ({**call, "args": inner.pass_on(final)[0][0]}, *args[1:]), kwargs

        return _Call(inner.arguments, pass_on)

    return read


def _of_custom_tool(function: Function) -> _Read:
    """Read the arguments of a function that no framework told us about.

    It may take each argument separately, or a dict of them as handler(args) and
    handler(args, context) do.
    """
    signature = _get_signature(function)
    parameters = list(signature.parameters.values()) if signature else []
    takes_first = bool(parameters) and parameters[0].kind in (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )
    after_first = signature.replace(parameters=parameters[1:]) if signature and takes_first else signature
    each, in_dict, others = _by_name(signature), _in_one("args"), _by_name(after_first, defaults=False)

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

        return _Call({**rest.arguments, **first.arguments}, pass_on)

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
) -> Function:
    """Return a function that only runs ``function`` after ``approve`` lets the call through."""

    async def approved(args: tuple[Any, ...], kwargs: dict[str, Any]) -> PassedOn:
        call = read(args, kwargs)
        final = await approve(call.arguments)
        return (args, kwargs) if final == call.arguments else call.pass_on(final)

    if awaited or _is_async(function):

        @functools.wraps(function)
        async def run_async(*args: Any, **kwargs: Any) -> Any:
            args, kwargs = await approved(args, kwargs)
            result = function(*args, **kwargs)
            return release(await result if inspect.isawaitable(result) else result)

        return run_async

    if inspect.isasyncgenfunction(function):

        @functools.wraps(function)
        async def stream(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            args, kwargs = await approved(args, kwargs)
            async with aclosing(function(*args, **kwargs)) as items:
                async for item in items:
                    yield release(item)

        return stream

    if inspect.isgeneratorfunction(function):

        @functools.wraps(function)
        def generate(*args: Any, **kwargs: Any) -> Iterator[Any]:
            args, kwargs = run_blocking(approved(args, kwargs))
            for item in function(*args, **kwargs):
                yield release(item)

        return generate

    @functools.wraps(function)
    def run(*args: Any, **kwargs: Any) -> Any:
        args, kwargs = run_blocking(approved(args, kwargs))
        result = function(*args, **kwargs)
        if not inspect.isawaitable(result):
            return release(result)

        async def finish() -> Any:
            return release(await result)

        return finish()

    return run


def check_named_function(function: Function, approve: Approve, release: Release) -> Function:
    """Check a function that takes each argument separately."""
    return check_function(function, _by_name(_get_signature(function)), approve, release)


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

        return _Call(plain, pass_on)

    return {
        name: checked(function, read) for name, function in _get_functions(tool, "on_invoke_tool").items()
    }


def _for_pydantic_ai(tool: Any, checked: _Checked) -> dict[str, Any]:
    replaced: dict[str, Any] = {
        name: checked(function, _by_name(_get_signature(function)))
        for name, function in _get_functions(tool, "function").items()
    }
    schema = getattr(tool, "function_schema", None)
    if schema is not None:
        # Agents call the function through this object.
        replaced["function_schema"] = copy.copy(schema)
        replaced["function_schema"].call = checked(schema.call, _in_one("args_dict"))
    return replaced


def _for_autogen(tool: Any, checked: _Checked) -> dict[str, Any]:
    names = ["run", "run_stream"]
    names += [name for name in ("run_json", "run_json_stream") if _is_own(tool, name, "autogen_core.tools.")]
    return {name: checked(function, _in_one("args")) for name, function in _get_functions(tool, *names).items()}


def _for_google_adk(tool: Any, checked: _Checked) -> dict[str, Any]:
    replaced = {}
    for name, function in _get_functions(tool, "func").items():
        replaced[name] = checked(_run_like_google_adk(tool, function), _by_name(_get_signature(function)))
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
        name: checked(function, _by_name(_get_signature(function)))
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


def _for_langchain(tool: Any, checked: _Checked) -> dict[str, Any]:
    skip = _get_injected_names(tool)
    names = ["func", "coroutine"]
    names += [name for name in ("_run", "_arun") if _is_own(tool, name, "langchain_core.tools.")]
    replaced = {
        name: checked(function, _by_name(_get_signature(function), skip))
        for name, function in _get_functions(tool, *names).items()
    }
    outer = [name for name in ("run", "arun", "invoke", "ainvoke") if _is_own(tool, name, "langchain_core.tools.")]
    for name, function in _get_functions(tool, *outer).items():
        replaced[name] = checked(function, _in_tool_call(function))
    return replaced


def _get_injected_names(tool: Any) -> frozenset[str]:
    """Return the arguments LangChain and LangGraph fill in themselves, such as the agent's state."""
    names = {"run_manager", "callbacks", *getattr(tool, "_injected_args_keys", ())}
    try:
        names |= tool.get_input_schema().model_fields.keys() - tool.tool_call_schema.model_fields.keys()
    except Exception:
        # A tool described with a JSON schema has none.
        pass
    return frozenset(names)


def _for_crewai(tool: Any, checked: _Checked) -> dict[str, Any]:
    framework = ("crewai.tools.base_tool", "crewai.tools.structured_tool")
    names = ["func"]
    names += [name for name in ("_run", "_arun", "run", "arun") if _is_own(tool, name, *framework)]
    return {
        name: checked(function, _by_name(_get_signature(function)))
        for name, function in _get_functions(tool, *names).items()
    }


#: Whichever of these a tool had first is the one Veto has always checked, and callers have to await it.
_AWAITED = ("func", "handler", "run", "execute", "call", "_call")
_AS_WRITTEN = ("function", "coroutine", "_run", "_arun", "arun", "acall", "aexecute")


def _for_custom_tool(tool: Any, checked: _Checked) -> dict[str, Any]:
    functions = _get_functions(tool, *_AWAITED, *_AS_WRITTEN)
    awaited = next((name for name in _AWAITED if name in functions), None)
    replaced = {
        name: checked(function, _of_custom_tool(function), awaited=name == awaited)
        for name, function in functions.items()
    }
    for name, function in _get_functions(tool, "invoke", "ainvoke").items():
        replaced[name] = checked(function, _in_tool_call(function))
    if not replaced and callable(tool):
        replaced["__call__"] = checked(tool.__call__, _of_custom_tool(tool.__call__))
    return replaced


_FRAMEWORKS: tuple[tuple[str, Callable[[Any, _Checked], dict[str, Any]]], ...] = (
    ("agents", _for_openai_agents),
    ("anthropic", _for_claude),
    ("autogen_core", _for_autogen),
    ("crewai", _for_crewai),
    ("google.adk", _for_google_adk),
    ("langchain_core", _for_langchain),
    ("pydantic_ai", _for_pydantic_ai),
)


def _replace_functions(tool: Any, checked: _Checked) -> dict[str, Any]:
    modules = [f"{kind.__module__}." for kind in type(tool).__mro__]
    for package, build in _FRAMEWORKS:
        if any(module.startswith(f"{package}.") for module in modules) and (replaced := build(tool, checked)):
            return replaced
    return _for_custom_tool(tool, checked)


def _is_function(tool: Any) -> bool:
    return inspect.isroutine(tool) or isinstance(tool, functools.partial)


def get_tool_name(tool: Any) -> Optional[str]:
    """Return the name rules know a tool by. For a plain function, that's the function's own name."""
    name = getattr(tool, "name", None)
    if _is_function(tool) and not isinstance(name, str):
        name = getattr(getattr(tool, "func", tool), "__name__", None)
    return name if isinstance(name, str) and name not in ("", "<lambda>") else None


def _runs_here(tool: Any) -> bool:
    if isinstance(tool, Mapping):
        return any(callable(value) for value in tool.values())
    if inspect.isclass(tool):
        return False
    if callable(tool):
        return True
    libraries = ("abc", "builtins", "pydantic.", "typing")
    kinds = [kind for kind in type(tool).__mro__ if not kind.__module__.startswith(libraries)]
    members = [*getattr(tool, "__dict__", {}).items(), *(item for kind in kinds for item in vars(kind).items())]
    return isinstance(tool, (list, tuple, set, frozenset)) or any(
        callable(member) and not inspect.isclass(member) and not name.startswith("_")
        for name, member in members
    )


def _describe_problem(tool: Any, name: Optional[str], runs_here: bool) -> str:
    label = name or (f"a {type(tool).__name__}" if not isinstance(tool, Mapping) else "a dict")
    if not runs_here:
        return (
            f"{label[0].upper()}{label[1:]} has no function to run, so Veto can't check it here. "
            "For MCP tools, use veto.wrap_mcp_tools(). For others, call veto.guard() before you run them."
        ) if name is None else (
            f"{label} has no function to run, so Veto can't check it here. "
            "For MCP tools, use veto.wrap_mcp_tools(). For others, call veto.guard() before you run them."
        )
    if name is None:
        return (
            f"Veto can't check {label} without a name, because rules go by name. "
            'Pass a function with a name of its own, or an object with a name such as "send_email".'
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
    approve: Callable[[str, Arguments], Awaitable[Arguments]],
    release: Callable[[str, Any], Any],
) -> T:
    """Return a copy of the tool that goes through the check, whichever function a framework calls.

    Raises:
        UncheckableToolError: If there is no function to put a check in front of.
    """
    name = get_tool_name(tool)

    def checked(function: Function, read: _Read, awaited: bool = False) -> Function:
        assert name is not None
        return check_function(
            function, read, functools.partial(approve, name), functools.partial(release, name), awaited
        )

    if name is not None and _is_function(tool):
        return checked(tool, _by_name(_get_signature(tool)))  # type: ignore[arg-type, return-value]

    replaced = {} if name is None or inspect.isclass(tool) else _replace_functions(tool, checked)
    if not replaced:
        runs_here = _runs_here(tool)
        raise UncheckableToolError(_describe_problem(tool, name, runs_here), runs_here=runs_here)

    try:
        wrapped = copy.copy(tool)
        call = replaced.pop("__call__", None)
        if call is not None:
            # Python looks this one up on the class.
            kind: Any = type(tool)
            wrapped.__class__ = type(kind)(kind.__name__, (kind,), {"__call__": staticmethod(call)})
        for attribute, value in replaced.items():
            object.__setattr__(wrapped, attribute, value)
    except Exception as error:
        raise UncheckableToolError(
            f"Veto can't check {name}, because its functions can't be replaced: {error}. "
            "Leave the tool out and call veto.guard() before you run it.",
            runs_here=True,
        ) from error
    return wrapped
