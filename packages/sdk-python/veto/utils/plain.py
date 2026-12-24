"""Turns Python values into the plain data that rules compare against."""

from __future__ import annotations

import dataclasses
import numbers
from collections.abc import Mapping
from datetime import date, time
from decimal import Decimal
from enum import Enum
from typing import Any


class PlainUrl(str):
    """A URL without a path, as the text without the slash that Pydantic adds."""

    #: The same URL with that slash. Rules match either one.
    with_slash: str


def _show_url(value: Any) -> str:
    text = str(value)
    if not type(value).__module__.startswith("pydantic") or getattr(value, "path", None) != "/":
        return text
    scheme, separator, rest = text.partition("://")
    url = PlainUrl(scheme + separator + rest.replace("/", "", 1))
    url.with_slash = text
    return url


def to_plain(value: Any, by_alias: bool = False, inside: tuple[int, ...] = ()) -> Any:
    """Return ``value`` as the text, numbers, lists and dicts it stands for.

    Frameworks hand a tool the types its signature asks for, such as ``Decimal``,
    an enum, a URL object or a Pydantic model. A rule on ``arguments.amount`` only
    matches a number, so without this it would miss ``Decimal("12000")``.
    ``by_alias`` names the fields of a Pydantic model as in its JSON schema.
    """
    if isinstance(value, Enum):
        return to_plain(value.value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if id(value) in inside:
        # An object that holds itself, such as session.user.session.
        return f"<{type(value).__name__}>"
    inside = (*inside, id(value))
    if isinstance(value, Mapping):
        return {
            key if isinstance(key, str) else str(to_plain(key)): to_plain(item, by_alias, inside)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_plain(item, by_alias, inside) for item in value]
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, (Decimal, numbers.Real)):
        number = float(value)
        return int(number) if number.is_integer() else number
    if isinstance(value, (date, time)):
        return value.isoformat()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {item.name: to_plain(getattr(value, item.name), by_alias, inside) for item in dataclasses.fields(value)}
    model_dump = getattr(type(value), "model_dump", None)
    if callable(model_dump):
        return to_plain(model_dump(value, by_alias=True) if by_alias else model_dump(value), by_alias, inside)
    return _show_url(value)
