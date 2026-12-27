"""Finds text inside a tool's result, and takes it out."""

from __future__ import annotations

import copy
import dataclasses
import re
from collections.abc import Iterator, Mapping
from numbers import Number
from typing import Any, Optional

from veto.utils.plain import to_plain

_WORD = re.compile(r"[\w$]+")


def read_result(value: Any, done: Optional[dict[int, tuple[Any, Any]]] = None) -> Any:
    """Return a result as text, numbers, lists and dicts, like ``to_plain``.

    Each object is read once, and whatever pointed at it still does. Records can
    point at each other in more ways than could ever be followed one by one.
    """
    done = {} if done is None else done
    if id(value) in done:
        return done[id(value)][1]

    fields = _shown_fields_of(value)
    if fields is not None:
        shown: dict[str, Any] = {}
        done[id(value)] = (value, shown)
        for key, item in fields.items():
            shown[_show_name(key)] = read_result(item, done)
        return shown
    if isinstance(value, (list, tuple, set, frozenset)):
        items: list[Any] = []
        done[id(value)] = (value, items)
        items.extend(read_result(item, done) for item in value)
        return items
    return to_plain(value)


def value_at(result: Any, path: list[str]) -> Any:
    """Return what a result from ``read_result`` holds at ``path``."""
    for name in path:
        result = result.get(name) if isinstance(result, dict) else None
    return result


def values_in(
    value: Any, name: Optional[str] = None, seen: Optional[set[tuple[int, Optional[str]]]] = None
) -> Iterator[tuple[Any, Optional[str]]]:
    """Yield what a result from ``read_result`` holds, each with the name of its field.

    A name of more than one word, such as an email address, is text of its own.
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
            yield from values_in(item, name, seen)
        return
    for field, item in value.items():
        if not _WORD.fullmatch(field):
            yield field, None
        yield from values_in(item, field, seen)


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
                end = max(end, *(stop for start, stop in spans if start < end), 0)
                spans = [(0, end), *(span for span in spans if span[0] >= end)]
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


def shows_more(shown: Any, expected: Any, pattern: re.Pattern[str]) -> bool:
    """Tell whether ``pattern`` finds something in ``shown`` that isn't in ``expected``.

    Both come from ``read_result``. The pattern alone can't tell, because it can also
    find the replacement: "[REDACTED]" holds a word of eight letters.
    """
    allowed = {(repr(item), name) for item, name in values_in(expected)}
    return any(
        (repr(item), name) not in allowed and replace_matches(item, name, pattern, "")[1] > 0
        for item, name in values_in(shown)
    )


class _HidingCopier:
    """Copies a result without the text that a pattern finds in it."""

    def __init__(self, pattern: re.Pattern[str], replacement: str):
        self.count = 0
        self._pattern = pattern
        self._replacement = replacement
        self._copies: dict[tuple[int, Optional[str]], tuple[Any, Any]] = {}

    def copy(self, value: Any, name: Optional[str] = None) -> Any:
        is_series = isinstance(value, (list, tuple, set, frozenset))
        key = (id(value), name if is_series else None)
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
                copied = self.copy(item, field)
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
        repeats: dict[str, int] = {}
        for key, item in fields.items():
            name = _show_name(key)
            hidden = None if _WORD.fullmatch(name) else self._replace(name)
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


def _show_name(key: Any) -> str:
    return key if isinstance(key, str) else str(to_plain(key))


def _fields_of(value: Any) -> Optional[Mapping[Any, Any]]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, type):
        return None
    if dataclasses.is_dataclass(value):
        return {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    if callable(getattr(type(value), "model_dump", None)):
        return {**vars(value), **(getattr(value, "model_extra", None) or {})}
    return None


def _shown_fields_of(value: Any) -> Optional[Mapping[Any, Any]]:
    """The same, with the fields that a Pydantic model computes."""
    if not isinstance(value, type) and callable(getattr(type(value), "model_dump", None)):
        try:
            return dict(value.model_dump())
        except Exception:
            # Pydantic can't show a model that holds itself.
            pass
    return _fields_of(value)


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
