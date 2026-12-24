"""What rules see of the arguments of a LangChain tool.

An argument can have an alias besides its name in the tool's function, LangChain
fills in defaults, and LangGraph adds values from the agent's state. Rules see
all of these. They don't see objects, such as LangGraph's store or an app's
settings.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import date, time
from enum import Enum
from numbers import Number
from pathlib import PurePath
from typing import Any, get_args
from uuid import UUID

from veto.core.passed_arguments import WatchedArguments
from veto.utils.plain import to_plain

_PLAIN = (str, bytes, Number, date, time, Enum, UUID, PurePath)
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


def _list_keys(model: Any, name: str, field: Any) -> tuple[str, ...]:
    """List where a model looks for the value of a field. It uses the first one that a call has."""
    aliases = _get_aliases(name, field)
    if hasattr(model, "model_config"):
        takes_name = model.model_config.get("populate_by_name") or model.model_config.get("validate_by_name")
    else:
        # Version 1 of Pydantic.
        takes_name = model.__config__.allow_population_by_field_name
    return (*aliases, name) if takes_name or not aliases else aliases


def _is_required(field: Any) -> bool:
    # Version 1 of Pydantic has no is_required().
    return field.is_required() if hasattr(field, "is_required") else bool(field.required)


def _get_default(field: Any) -> Any:
    if _is_required(field):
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


def _fill_in(value: Any, annotation: Any) -> Any:
    """Add the defaults that an object inside an argument gets."""
    if isinstance(value, list):
        return [_fill_in(item, annotation) for item in value]
    if not isinstance(value, dict):
        return value
    for model in _list_models(annotation):
        keys = {name: _list_keys(model, name, field) for name, field in model.model_fields.items()}
        missing = {name for name in keys if not any(key in value for key in keys[name])}
        if any(_is_required(model.model_fields[name]) for name in missing):
            continue
        filled = dict(value)
        for name, field in model.model_fields.items():
            if name not in missing:
                filled.update({key: _fill_in(value[key], field.annotation) for key in keys[name] if key in value})
            elif (default := _get_default(field)) is not None:
                filled[keys[name][0]] = _to_plain(default)
                if name in value:
                    # The model ignores this one, because it only looks for the alias.
                    filled[name] = _to_plain(default)
        return filled
    return value


class LangChainArguments:
    """Turns the arguments of a tool into what rules see, and back into what the tool gets.

    ``for_model`` says that the model wrote them and LangChain still has to read
    them. Without it they are what LangChain passes the tool's function.
    """

    def __init__(self, tool: Any, for_model: bool = True) -> None:
        self._injected = set(getattr(tool, "_injected_args_keys", ()))
        schema, self._fields = self._get_fields(tool)
        self._names = {name: (name, *_get_aliases(name, field)) for name, field in self._fields.items()}
        self._keys = {
            name: _list_keys(schema, name, field) if for_model else (name,) for name, field in self._fields.items()
        }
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

    def _show_value(self, name: str, value: Any) -> Any:
        if name in self._injected:
            value = _leave_out_objects(value)
        return _NOTHING if name in self._hidden or value is _NOTHING else _to_plain(value)

    def watch(self, passed: Any) -> WatchedArguments:
        """Notice when the program changes arguments that the model wrote."""
        return WatchedArguments(lambda: passed, self.show)

    def show_given(self, passed: Any) -> Any:
        """Return what rules see of the arguments that came with the call, without any defaults."""
        if not isinstance(passed, Mapping):
            return to_plain(passed)
        given = {name: self._show_value(name, value) for name, value in passed.items()}
        return {name: value for name, value in given.items() if value is not _NOTHING}

    def show(self, passed: Any) -> Any:
        given = self.show_given(passed)
        if not isinstance(passed, Mapping):
            return given
        shown = dict(given)
        for name, field in self._fields.items():
            key = next((key for key in self._keys[name] if key in passed), None)
            default = _get_default(field) if key is None else None
            if key is None and default is None:
                continue
            value = self._show_value(name, default) if key is None else given.get(key, _NOTHING)
            if value is not _NOTHING:
                value = _fill_in(value, getattr(field, "annotation", None))
                shown.update({each: value for each in self._names[name] if self._stands_for[each] == name})
        return shown

    def restore(self, passed: Mapping[str, Any], shown: dict[str, Any], final: dict[str, Any]) -> dict[str, Any]:
        """Return the arguments to pass on, with everything that a validator changed."""
        changes: dict[str, Any] = {}
        for name, value in final.items():
            if name not in shown or shown[name] != value:
                changes.setdefault(self._stands_for.get(name, name), value)

        restored = {}
        for key, value in passed.items():
            name = self._stands_for.get(key, key)
            is_kept = any(each in final for each in self._names.get(name, (name,)))
            if name not in changes and (is_kept or key not in shown or name in self._injected):
                restored[key] = value

        for name, value in changes.items():
            before = passed.get(name)
            if name in self._injected and isinstance(before, Mapping) and isinstance(value, Mapping):
                # A validator doesn't see the objects in the agent's state.
                value = {**before, **value}
            restored[self._keys.get(name, (name,))[0]] = value
        return restored
