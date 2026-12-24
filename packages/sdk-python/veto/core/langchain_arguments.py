"""What rules see of the arguments of a LangChain tool.

An argument can have an alias besides its name in the tool's function, LangChain
converts what the model wrote and fills in defaults, and LangGraph adds values
from the agent's state. Rules see all of these. When LangChain changes what the
model wrote, they see that as well, in a second check. They don't see objects,
such as LangGraph's store or an app's settings.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterator, Mapping
from dataclasses import fields, is_dataclass
from datetime import date, time
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from numbers import Number, Real
from pathlib import PurePath
from typing import Any, Optional, get_args
from uuid import UUID

from veto.core.passed_arguments import WatchedArguments, copy_data
from veto.utils.plain import to_plain

_PLAIN = (str, bytes, Number, date, time, Enum, UUID, PurePath)
_DATA = (str, Real, Decimal)
_NOTHING: Any = object()


def _leave_out_objects(value: Any) -> Any:
    """Return the plain values in ``value``, or ``_NOTHING`` when it only holds objects."""
    if value is None or isinstance(value, _PLAIN):
        return value
    if isinstance(value, Mapping):
        parts = {name: _leave_out_objects(item) for name, item in value.items()}
        kept: Any = {name: part for name, part in parts.items() if part is not _NOTHING}
        return kept if kept or not parts else _NOTHING
    if isinstance(value, (list, tuple, set, frozenset)):
        kept = [part for part in map(_leave_out_objects, value) if part is not _NOTHING]
        return kept if kept or not value else _NOTHING
    return _NOTHING


def _merge(by_alias: Any, by_name: Any) -> Any:
    if isinstance(by_alias, dict) and isinstance(by_name, dict):
        return {**by_alias, **{name: _merge(by_alias.get(name, value), value) for name, value in by_name.items()}}
    if isinstance(by_alias, list) and isinstance(by_name, list) and len(by_alias) == len(by_name):
        return [_merge(first, second) for first, second in zip(by_alias, by_name)]
    return by_name


def _to_plain(value: Any) -> Any:
    """Return plain data that has the fields of a model under both of their names."""
    return _merge(to_plain(value, by_alias=True), to_plain(value))


def _get_aliases(name: str, field: Any) -> tuple[str, ...]:
    alias = getattr(field, "validation_alias", None) or getattr(field, "alias", None)
    choices = getattr(alias, "choices", [alias])
    return tuple(choice for choice in choices if isinstance(choice, str) and choice != name)


def _takes_one_value(tool: Any) -> bool:
    """Whether it's LangChain's Tool, which passes its only value to the function by position."""
    return any(
        kind.__name__ == "Tool" and kind.__module__.startswith("langchain_core.tools") for kind in type(tool).__mro__
    )


def _list_value_names(tool: Any) -> Iterator[str]:
    """List what the schema and the functions of a Tool call its only value."""
    if isinstance(tool.args_schema, dict):
        yield from tool.args_schema.get("properties", ())
    for function in filter(callable, (getattr(tool, name, None) for name in ("func", "coroutine", "_run", "_arun"))):
        try:
            first = next(iter(inspect.signature(function).parameters.values()))
        except (StopIteration, TypeError, ValueError):
            continue
        if first.kind in (first.POSITIONAL_ONLY, first.POSITIONAL_OR_KEYWORD):
            yield first.name


def _list_keys(model: Any, name: str, field: Any) -> tuple[str, ...]:
    """List where a model looks for the value of a field. It uses the first one that a call has."""
    aliases = _get_aliases(name, field)
    if not aliases:
        return (name,)
    if hasattr(model, "model_config"):
        takes_name = model.model_config.get("populate_by_name") or model.model_config.get("validate_by_name")
    else:
        # Version 1 of Pydantic.
        takes_name = model.__config__.allow_population_by_field_name
    return (*aliases, name) if takes_name else aliases


def _is_required(field: Any) -> bool:
    # Version 1 of Pydantic has no is_required().
    return field.is_required() if hasattr(field, "is_required") else bool(field.required)


def _get_default(field: Any) -> Any:
    if field is None or _is_required(field):
        return None
    try:
        return field.get_default(call_default_factory=True) if hasattr(field, "is_required") else field.get_default()
    except Exception:
        # It depends on the other arguments.
        return None


def _list_models(annotation: Any) -> Iterator[Any]:
    """List the models in an annotation such as Optional[list[Payment]]."""
    if hasattr(annotation, "model_fields"):
        yield annotation
    for part in get_args(annotation):
        yield from _list_models(part)


def _show_fields(
    written: dict[str, Any], model: Any, show: Callable[[str, Any], Any], get_missing: Callable[[str], Any]
) -> dict[str, Any]:
    """Show an object as a model reads it. ``get_missing`` returns the value of a field that it doesn't have."""
    shown = dict(written)
    for name, field in model.model_fields.items():
        keys = _list_keys(model, name, field)
        if any(key in written for key in keys):
            shown.update({key: show(name, written[key]) for key in keys if key in written})
        elif (missing := get_missing(name)) is not None:
            shown[keys[0]] = _to_plain(missing)
            if name in written:
                # The model ignores this one, because it only looks for the alias.
                shown[name] = _to_plain(missing)
    return shown


def _fill_in(value: Any, annotation: Any) -> Any:
    """Add the defaults that an object inside an argument gets."""
    if isinstance(value, list):
        return [_fill_in(item, annotation) for item in value]
    if not isinstance(value, dict):
        return value
    for model in _list_models(annotation):
        of = model.model_fields
        if not any(
            _is_required(field) and not any(key in value for key in _list_keys(model, name, field))
            for name, field in of.items()
        ):
            return _show_fields(
                value,
                model,
                lambda name, item: _fill_in(item, of[name].annotation),
                lambda name: _get_default(of[name]),
            )
    return value


def _get_items(value: Any) -> Optional[dict[str, Any]]:
    """Return what is in a dict or a dataclass."""
    if isinstance(value, Mapping):
        return {str(to_plain(key)): item for key, item in value.items()}
    if is_dataclass(value) and not isinstance(value, type):
        return {item.name: getattr(value, item.name) for item in fields(value)}
    return None


def _is_same(written: Any, converted: Any) -> bool:
    """Whether a value stayed as the model wrote it. An object may have got more fields."""
    if isinstance(written, dict) and isinstance(converted, dict):
        return all(name in converted and _is_same(item, converted[name]) for name, item in written.items())
    if isinstance(written, list) and isinstance(converted, list):
        return len(written) == len(converted) and all(map(_is_same, written, converted))
    return bool(written == converted) and isinstance(written, bool) == isinstance(converted, bool)


def _list_changes(shown: dict[str, Any], final: dict[str, Any]) -> set[str]:
    """List the arguments that validators changed, added or left out."""
    return {
        name for name in shown.keys() | final.keys()
        if name not in shown or name not in final or shown[name] != final[name]
    }


def _show_converted(written: Any, converted: Any) -> Any:
    """Show a value as the tool gets it.

    What isn't plain data, such as a date or a URL, stays as the model wrote it.
    """
    if isinstance(converted, Enum):
        return _show_converted(written, converted.value)
    if getattr(converted, "__pydantic_root_model__", False):
        return _show_converted(written, converted.root)
    if converted is None or isinstance(converted, _DATA):
        return written if _is_same(written, converted) else to_plain(converted)

    model = type(converted) if hasattr(type(converted), "model_fields") else None
    items = _get_items(converted)
    if isinstance(written, dict) and model is not None:
        return _show_fields(
            written,
            model,
            lambda name, item: _show_converted(item, getattr(converted, name)),
            lambda name: getattr(converted, name),
        )
    if isinstance(written, dict) and items is not None:
        shown = {
            name: _show_converted(written[name], item) if name in written else _to_plain(item)
            for name, item in items.items()
        }
        return {**written, **shown}
    if isinstance(written, list) and isinstance(converted, (list, tuple)) and len(written) == len(converted):
        return [_show_converted(*pair) for pair in zip(written, converted)]
    if isinstance(written, list) and isinstance(converted, (set, frozenset)):
        # A set has an order of its own.
        plain = to_plain(converted)
        is_data = all(isinstance(item, (*_DATA, Enum)) for item in converted)
        return plain if is_data and any(item not in plain for item in written) else written
    has_parts = model is not None or items is not None or isinstance(converted, (list, tuple, set, frozenset))
    return _to_plain(converted) if has_parts else written


@lru_cache
def _make_optional(schema: Any, names: frozenset[str]) -> Any:
    """Return a schema that also reads a call without the arguments that LangGraph adds."""
    if not names:
        return schema
    annotations = {"__module__": schema.__module__, "__annotations__": dict.fromkeys(names, Any)}
    return type(schema)(schema.__name__, (schema,), {**annotations, **dict.fromkeys(names)})


class LangChainArguments:
    """Turns the arguments of a tool into what rules see, and back into what the tool gets.

    ``for_model`` says that the model wrote them and LangChain still has to read
    them. Without it they are what LangChain passes the tool's function.
    """

    def __init__(self, tool: Any, for_model: bool = True) -> None:
        self._injected = set(getattr(tool, "_injected_args_keys", ()))
        schema, self._fields = self._get_fields(tool)
        #: LangChain converts a call only when the tool has a Pydantic schema of its own.
        self._schema = schema if isinstance(getattr(tool, "args_schema", None), type) else None
        if _takes_one_value(tool) and not for_model:
            # The parameters of the function say what it gets.
            self._fields = {}
        has_one_value = _takes_one_value(tool) and len(self._fields) == 1
        others = tuple(_list_value_names(tool)) if has_one_value else ()
        self._names = {name: (name, *_get_aliases(name, field), *others) for name, field in self._fields.items()}
        self._keys = {
            name: _list_keys(schema, name, field) if for_model else (name,) for name, field in self._fields.items()
        }
        #: Where the model puts the only value of a Tool.
        self.value_key: Optional[str] = next(iter(self._keys.values()))[0] if has_one_value else None
        #: Without a Pydantic schema, LangChain takes that value from a call whatever its name is there.
        self._takes_any_name = has_one_value and schema is None
        own = {name: name for name in self._fields}
        aliases = {alias: name for name in self._fields for alias in self._names[name][1:]}
        #: Which argument a name stands for. An alias of one can be the name of another.
        self._stands_for = {**own, **aliases} if for_model else {**aliases, **own}
        self._hidden = {"run_manager", "callbacks"} - self._fields.keys()
        self._hidden.update(
            name for name, field in self._fields.items()
            if "InjectedToolCallId" in repr(getattr(field, "metadata", None))
        )

    def _get_fields(self, tool: Any) -> tuple[Any, dict[str, Any]]:
        if _takes_one_value(tool) and not isinstance(tool.args_schema, type):
            # LangChain tells the model to call it __arg1 when the tool has no schema.
            names = (tool.args_schema or {}).get("properties") or ["__arg1"]
            return None, {next(iter(names)): None}
        try:
            schema = tool.get_input_schema()
            fields, for_model = (
                getattr(model, "model_fields", None) or model.__fields__ for model in (schema, tool.tool_call_schema)
            )
        except Exception:
            # A tool described with a JSON schema has none.
            return None, {}
        self._injected |= fields.keys() - for_model.keys()
        # LangChain makes these up for a function that takes *args or **kwargs.
        return schema, {name: field for name, field in fields.items() if name not in ("args", "kwargs")}

    def _find_key(self, name: str, passed: Mapping[str, Any]) -> Optional[str]:
        """Return where LangChain finds an argument in a call."""
        if self._takes_any_name and name == self.value_key:
            return next(iter(passed)) if len(passed) == 1 else None
        return next((key for key in self._keys.get(name, (name,)) if key in passed), None)

    def _show_value(self, name: str, value: Any) -> Any:
        if name in self._injected:
            value = _leave_out_objects(value)
        return _NOTHING if name in self._hidden or value is _NOTHING else _to_plain(value)

    def watch(self, passed: Any) -> WatchedArguments:
        """Notice when the program changes arguments that the model wrote. Rules see what the tool gets."""
        return WatchedArguments(
            lambda: passed,
            lambda written: self.show(written, self._convert(written)),
            lambda shown, final: self._describe_second_conversion(passed, shown, final),
        )

    def watch_written(
        self, passed: Any, shown: Any, final: Any, keep_rest: bool = False
    ) -> Optional[WatchedArguments]:
        """The same, but rules see what the model wrote and the defaults. None when the tool gets just that.

        ``shown`` is what rules saw of what the tool gets, and ``final`` what validators made of it.
        With ``keep_rest`` they also see the rest of that, such as a default that only the tool's function has.
        """
        if not isinstance(passed, Mapping):
            return None

        def find_problem(shown_now: Any, final_now: Any) -> Optional[str]:
            names = sorted(_list_changes(shown_now, final_now) - _list_changes(shown, final))
            return names and (
                f"A validator changed {names[0]} as the model wrote it, but not what the tool's schema makes of it, "
                "so the tool would get a value the validator doesn't want. Nothing ran. "
                "Have the validator change both values."
            ) or None

        rest = shown if keep_rest else {}
        written = WatchedArguments(lambda: passed, lambda now: {**rest, **self.show(now)}, find_problem)
        is_same = all(_is_same(written.shown[name], shown.get(name, _NOTHING)) for name in self.show_given(passed))
        return None if is_same else written

    def _describe_second_conversion(self, passed: Any, shown: Any, final: Any) -> Optional[str]:
        """Say which value LangChain would convert twice, because a validator changed what came out the first time."""
        if final == shown or not isinstance(passed, Mapping):
            return None

        def pass_on(changed: dict[str, Any]) -> dict[str, Any]:
            args = self.restore(passed, shown, changed)
            return dict(self.show(args, self._convert(args)))

        once = pass_on(final)
        twice = pass_on(once)
        name = next((name for name, value in once.items() if value != twice.get(name)), None)
        return None if name is None else (
            f"A validator changed {name}, and LangChain would convert the new value once more, "
            "so the tool would get something else. Nothing ran. "
            "Use veto.wrap() for this tool, because it runs after LangChain converted the arguments."
        )

    def split(self, args: Any) -> tuple[Any, dict[str, Any]]:
        """Separate what the model wrote from what LangGraph adds."""
        if not isinstance(args, Mapping):
            return args, {}
        added = {name: value for name, value in args.items() if name in self._injected}
        return {name: value for name, value in args.items() if name not in added}, added

    def _convert(self, written: Any) -> Any:
        """Return what LangChain makes of a call, or None when it doesn't convert the call or refuses it."""
        if self._schema is None or not isinstance(written, Mapping):
            return None
        added = frozenset(name for name in self._injected & self._fields.keys() if _is_required(self._fields[name]))
        try:
            schema = _make_optional(self._schema, added)
            # LangGraph drops what the model wrote for its own arguments. A validator may write into the rest.
            values = copy_data(self.split(written)[0])
            return schema.model_validate(values) if hasattr(schema, "model_validate") else schema.parse_obj(values)
        except Exception:
            return None

    def show_given(self, passed: Any) -> Any:
        """Return what rules see of the arguments that came with the call, without any defaults."""
        if not isinstance(passed, Mapping):
            return to_plain(passed)
        given = {name: self._show_value(name, value) for name, value in passed.items()}
        return {name: value for name, value in given.items() if value is not _NOTHING}

    def show(self, passed: Any, converted: Any = None) -> Any:
        """Return what rules see of a call. ``converted`` is what LangChain makes of it, when that comes later."""
        given = self.show_given(passed)
        if not isinstance(passed, Mapping):
            return given
        shown = dict(given)
        for name, field in self._fields.items():
            key = self._find_key(name, passed)
            missing = None
            if key is None:
                missing = _get_default(field) if converted is None else getattr(converted, name)
                if missing is None:
                    continue
            value = self._show_value(name, missing) if key is None else given.get(key, _NOTHING)
            if value is _NOTHING:
                continue
            if converted is None:
                value = _fill_in(value, getattr(field, "annotation", None))
            elif key is not None:
                value = _show_converted(value, getattr(converted, name))
            shown.update({each: value for each in self._names[name] if self._stands_for[each] == name})
        return shown

    def restore(self, passed: Mapping[str, Any], shown: dict[str, Any], final: dict[str, Any]) -> dict[str, Any]:
        """Return the arguments to pass on, with everything that a validator changed."""
        stands_for = self._stands_for
        if self._takes_any_name and len(passed) == 1:
            stands_for = {**stands_for, next(iter(passed)): next(iter(self._fields))}
        changes: dict[str, Any] = {}
        for name, value in final.items():
            if name not in shown or shown[name] != value:
                changes.setdefault(stands_for.get(name, name), value)

        restored = {}
        for key, value in passed.items():
            name = stands_for.get(key, key)
            is_kept = key in final or any(each in final for each in self._names.get(name, ()))
            if name not in changes and (is_kept or key not in shown or name in self._injected):
                restored[key] = value

        for name, value in changes.items():
            before = passed.get(name)
            if name in self._injected and isinstance(before, Mapping) and isinstance(value, Mapping):
                # A validator doesn't see the objects in the agent's state.
                value = {**before, **value}
            restored[self._find_key(name, passed) or self._keys.get(name, (name,))[0]] = value
        return restored
