from __future__ import annotations

import math
import re
from typing import Any, Optional, Union

_NUMBER_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?", re.ASCII | re.IGNORECASE)


def read_number(value: Any) -> Optional[Union[int, float]]:
    """Return the number in a value, including one sent as text, or ``None`` when there isn't one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        if _NUMBER_TEXT.fullmatch(value.strip()) is None:
            return None
    elif not hasattr(value, "__float__"):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def exceeds_percent_of(value: Any, percent: Any, reference: Any, unreadable_matches: bool) -> bool:
    """Tell whether a value is more than a percentage of another one. Nothing is a percentage of 0.

    When both were sent but one can't be read as a number, the answer is ``unreadable_matches``.
    """
    limit, number, whole = read_number(percent), read_number(value), read_number(reference)
    if limit is None or whole == 0:
        return False
    if number is not None and whole is not None:
        return number > whole * limit / 100

    were_sent = all(read_number(sent) is not None or is_unreadable_number(sent) for sent in (value, reference))
    return were_sent and unreadable_matches


def is_unreadable_number(value: Any) -> bool:
    """Tell whether a value was sent that can't be compared with a limit, such as "12,000"."""
    is_empty = value is None or (isinstance(value, str) and not value.strip())
    return not is_empty and read_number(value) is None
