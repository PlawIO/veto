"""Finds text inside a tool's result, and takes it out."""

from __future__ import annotations

import copy
import dataclasses
import re
from collections.abc import Iterator, Mapping
from contextlib import suppress
from numbers import Number
from typing import Any, Optional

from veto.utils.plain import to_plain

_WORD = re.compile(r"[\w$]+")
_DIGIT = re.compile(r"\d")


class _Record(dict[str, Any]):
    """The fields of an object, under the names that JSON shows for them."""

    #: The names that aren't text, because a class declares them or they're numbers.
    fixed: frozenset[str] = frozenset()


def read_result(value: Any) -> tuple[Any, Any]:
    """Return a result as text, numbers, lists and dicts, as Pydantic dumps it and as Python prints it.

    An agent sees one or the other. MCP sends the dump, LangChain sends what Python
    prints. A dump can leave out or mask a field that is still printed.
    """
    printer = _Reader()
    printed = printer.read(value)
    if not printer.has_models:
        return printed, printed
    # A result that holds itself has more ways through it than a dump can follow. JSON refuses it at once.
    dumper = _Reader(printer.declared, {"mode": "json"} if printer.has_loop else {})
    return dumper.read(value), printed


class _Reader:
    """Reads each object of a result once, and whatever pointed at it still does.

    Records can point at each other in more ways than could ever be followed one by one.
    """

    def __init__(self, declared: Optional[set[str]] = None, dump_options: Optional[dict[str, str]] = None):
        self.has_models = False
        self.has_loop = False
        #: The names that classes give their fields. In a dump they look like the names in a dict.
        self.declared: set[str] = declared or set()
        #: Without them, a model is read the way Python prints it.
        self._dump_options = dump_options
        self._done: dict[int, tuple[Any, Any]] = {}
        self._open: set[int] = set()

    def read(self, value: Any, in_dump: bool = False) -> Any:
        if id(value) in self._done:
            self.has_loop = self.has_loop or id(value) in self._open
            return self._done[id(value)][1]

        if _is_model(value):
            self.has_models = True
            dump = None if self._dump_options is None else _dump(value, self._dump_options)
            if dump is not None:
                read = self.read(dump, in_dump=True)
                self._done[id(value)] = (value, read)
                return read
            if _is_root_model(value):
                return self.read(value.root, in_dump)

        fields = _shown_fields_of(value)
        if fields is None and not isinstance(value, (list, tuple, set, frozenset)):
            return to_plain(value)

        shown: Any = [] if fields is None else _Record()
        self._done[id(value)] = (value, shown)
        self._open.add(id(value))
        if fields is None:
            shown.extend(self.read(item, in_dump) for item in value)
        else:
            self._read_fields(value, fields, shown, in_dump)
        self._open.remove(id(value))
        return shown

    def _read_fields(self, value: Any, fields: Mapping[Any, Any], shown: _Record, in_dump: bool) -> None:
        for key, item in fields.items():
            name, read = _show_name(key), self.read(item, in_dump)
            # A dict can hold both 1 and "1". JSON shows the same name for them.
            shown[name] = [shown[name], read] if name in shown else read
        shown.fixed = _fixed_names(value, fields)
        if in_dump:
            shown.fixed |= self.declared
        elif not isinstance(value, Mapping):
            self.declared |= shown.fixed | _aliases_of(value)


def values_in(
    value: Any,
    every_name: bool = False,
    name: Optional[str] = None,
    seen: Optional[set[tuple[int, Optional[str]]]] = None,
) -> Iterator[tuple[Any, Optional[str]]]:
    """Yield what a result from ``read_result`` holds, each with the name of its field.

    A name of more than one word or with a digit, such as an email address or a
    key, is text of its own. Other names only are with ``every_name``, or a rule for
    "password" would stop each result that has a field ``password_changed``.
    """
    seen = set() if seen is None else seen
    if not isinstance(value, (dict, list)):
        yield value, name
        return
    key = (id(value), name if isinstance(value, list) else None)
    if key in seen:
        return
    seen.add(key)
    if isinstance(value, list):
        for item in value:
            yield from values_in(item, every_name, name, seen)
        return
    fixed = getattr(value, "fixed", ())
    for field, item in value.items():
        if not _WORD.fullmatch(field) or (field not in fixed and (every_name or _DIGIT.search(field))):
            yield field, None
        yield from values_in(item, every_name, field, seen)


def number_as_text(value: Any) -> Any:
    """Turn a number into text, so that a pattern can read the field that a rule names."""
    return str(value) if _is_number(value) else value


def replace_matches(
    value: Any, name: Optional[str], pattern: re.Pattern[str], replacement: str
) -> tuple[Any, int]:
    """Return one plain value without what ``pattern`` finds in it, and how many matches there were.

    A field's name counts as the label in front of its value. A pattern for
    "MRN: 00123456" also finds a field ``mrn`` that holds "00123456" or 123456.
    A number without its label isn't text, or a pattern for card numbers would
    find every timestamp.
    """
    if not isinstance(value, str) and not _is_number(value):
        return value, 0

    text = str(value)
    spans = [match.span() for match in pattern.finditer(text)] if isinstance(value, str) else []
    if name is not None:
        offset = len(name) + 2
        for match in pattern.finditer(f"{name}: {text}"):
            if match.start() < len(name) and match.end() > offset:
                end = match.end() - offset
                covered = [span for span in spans if span[0] < end]
                if covered:
                    end = max(end, covered[-1][1])
                spans = [(0, end), *spans[len(covered) :]]
    if not spans:
        return value, 0

    shown, position = "", 0
    for start, stop in spans:
        shown += text[position:start] + replacement
        position = stop
    return shown + text[position:], len(spans)


def hide(value: Any, path: list[str], pattern: re.Pattern[str], replacement: str) -> tuple[Any, int]:
    """Return ``value`` without what ``pattern`` finds at ``path``, and how many matches there were.

    The tool's own object doesn't change. The copy keeps the types of dicts, lists,
    dataclasses and Pydantic models. An object of another kind becomes the text that
    Python shows for it.
    """
    if _is_root_model(value):
        path = ["root", *path]
    if not path:
        copier = _HidingCopier(pattern, replacement)
        hidden = copier.copy(number_as_text(to_plain(value)) if isinstance(value, Number) else value)
        return (hidden, copier.count) if copier.count > 0 else (value, 0)

    fields = _fields_of(value)
    if fields is None or path[0] not in fields:
        return value, 0
    item, count = hide(fields[path[0]], path[1:], pattern, replacement)
    if count == 0:
        return value, 0
    if isinstance(value, Mapping):
        clone = _emptied(value)
        clone.update({**value, path[0]: item})
    else:
        clone = copy.copy(value)
        _set_field(clone, path[0], item)
    return clone, count


def still_shows(hidden: Any, value: Any, path: list[str], pattern: re.Pattern[str], replacement: str) -> bool:
    """Tell whether ``hidden`` still shows something that ``pattern`` finds at ``path`` in ``value``.

    The pattern alone can't tell, because it can also find the replacement:
    "[REDACTED]" holds a word of eight letters.
    """
    checked = None
    for before, after in zip(read_result(value), read_result(hidden)):
        if after is checked:
            continue
        checked = after
        expected, _ = hide(before, path, pattern, replacement)
        for name in path:
            expected, after = (part.get(name) if isinstance(part, dict) else None for part in (expected, after))
        allowed = {(repr(item), label) for item, label in values_in(expected, every_name=True)}
        for item, label in values_in(number_as_text(after), every_name=True):
            if (repr(item), label) not in allowed and replace_matches(item, label, pattern, "")[1] > 0:
                return True
    return False


class _HidingCopier:
    """Copies a result without the text that a pattern finds in it."""

    def __init__(self, pattern: re.Pattern[str], replacement: str):
        self.count = 0
        self._pattern = pattern
        self._replacement = replacement
        self._copies: dict[tuple[int, Optional[str]], tuple[Any, Any]] = {}

    def copy(self, value: Any, name: Optional[str] = None) -> Any:
        is_series = isinstance(value, (list, tuple, set, frozenset))
        key = (id(value), name if is_series or _is_root_model(value) else None)
        if key in self._copies:
            return self._copies[key][1]

        if is_series:
            return self._copy_series(key, value, name)
        if isinstance(value, Mapping):
            clone = _emptied(value)
            self._copies[key] = (value, clone)
            self._copy_fields(value, clone)
            return clone

        fields = _fields_of(value)
        if fields is None:
            hidden = self._replace(to_plain(value), name)
            return value if hidden is None else hidden

        clone = copy.copy(value)
        self._copies[key] = (value, clone)
        extra = getattr(clone, "model_extra", None) or {}
        for field, item in fields.items():
            if field not in extra:
                copied = self.copy(item, name if _is_root_model(value) else field)
                if copied is not item:
                    _set_field(clone, field, copied)
        if extra:
            given = dict(extra)
            extra.clear()
            self._copy_fields(given, extra)
        return clone

    def _copy_series(self, key: tuple[int, Optional[str]], value: Any, name: Optional[str]) -> Any:
        if isinstance(value, list):
            items: list[Any] = []
            self._copies[key] = (value, items)
            items.extend(self.copy(item, name) for item in value)
            return items

        items = [self.copy(item, name) for item in value]
        if key not in self._copies:
            make = getattr(value, "_make", tuple if isinstance(value, tuple) else type(value))
            self._copies[key] = (value, make(items))
        return self._copies[key][1]

    def _copy_fields(self, fields: Mapping[Any, Any], clone: dict[Any, Any]) -> None:
        taken = {_show_name(key) for key in fields}
        fixed = _fixed_names(fields, fields)
        repeats: dict[str, int] = {}
        for key, item in fields.items():
            name = _show_name(key)
            hidden = None if name in fixed else self._replace(name)
            if hidden is None:
                clone[key] = self.copy(item, name)
                continue
            free = hidden
            while free in taken:
                repeats[hidden] = repeats.get(hidden, 1) + 1
                free = f"{hidden} {repeats[hidden]}"
            taken.add(free)
            clone[free] = self.copy(item, name)

    def _replace(self, value: Any, name: Optional[str] = None) -> Optional[str]:
        hidden, count = replace_matches(value, name, self._pattern, self._replacement)
        self.count += count
        return hidden if count > 0 else None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_model(value: Any) -> bool:
    return callable(getattr(type(value), "model_dump", None))


def _is_root_model(value: Any) -> bool:
    """Tell whether this is a Pydantic model that stands for one value, such as a list."""
    return bool(getattr(type(value), "__pydantic_root_model__", False))


def _show_name(key: Any) -> str:
    return key if isinstance(key, str) else str(to_plain(key))


def _fields_of(value: Any) -> Optional[Mapping[Any, Any]]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, type):
        return None
    if dataclasses.is_dataclass(value):
        return {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    if _is_model(value):
        # A database row also holds the state of its session. Nothing shows that.
        declared = _declared_fields_of(type(value))
        fields = {name: item for name, item in vars(value).items() if name in declared or not declared}
        return {**fields, **(getattr(value, "model_extra", None) or {})}
    return None


def _shown_fields_of(value: Any) -> Optional[Mapping[Any, Any]]:
    """The same, with the fields that a Pydantic model computes and without those it never shows."""
    fields = _fields_of(value)
    if fields is None or not _is_model(value):
        return fields
    shown = dict(fields)
    for name, info in _declared_fields_of(type(value)).items():
        if getattr(info, "exclude", None) and not info.repr:
            shown.pop(name, None)
        elif name not in shown:
            with suppress(Exception):
                # Python can't print a model either when one of its fields can't be computed.
                shown[name] = getattr(value, name)
    return shown


def _declared_fields_of(model_type: type) -> Mapping[str, Any]:
    """What the class of a Pydantic model says about its fields, with the ones it computes."""
    decorators = getattr(model_type, "__pydantic_decorators__", None)
    computed = {name: field.info for name, field in getattr(decorators, "computed_fields", {}).items()}
    return {**getattr(model_type, "model_fields", {}), **computed}


def _aliases_of(value: Any) -> set[str]:
    """The names that a dump can show instead of the ones in the class."""
    fields = _declared_fields_of(type(value)).values() if _is_model(value) else ()
    aliases = {getattr(field, "serialization_alias", None) or getattr(field, "alias", None) for field in fields}
    return {alias for alias in aliases if alias}


def _dump(model: Any, options: dict[str, str]) -> Any:
    try:
        return model.model_dump(**options)
    except Exception:
        return None


def _fixed_names(value: Any, fields: Mapping[Any, Any]) -> frozenset[str]:
    if isinstance(value, _Record):
        return value.fixed
    if isinstance(value, Mapping):
        numbers = {_show_name(key) for key in fields if _is_number(to_plain(key))}
        return frozenset(numbers.difference(fields))
    extra = getattr(value, "model_extra", None) or {}
    return frozenset(name for name in fields if name not in extra)


def _set_field(clone: Any, name: str, item: Any) -> None:
    extra = getattr(clone, "model_extra", None) or {}
    if name in extra:
        extra[name] = item
    else:
        object.__setattr__(clone, name, item)


def _emptied(value: Mapping[Any, Any]) -> dict[Any, Any]:
    """An empty dict of the same type, such as an OrderedDict."""
    if type(value) is dict or not isinstance(value, dict):
        return {}
    try:
        clone = copy.copy(value)
        clone.clear()
    except Exception:
        return {}
    return clone
