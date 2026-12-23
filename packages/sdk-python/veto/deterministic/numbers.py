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


def is_unreadable_number(value: Any) -> bool:
    """Tell whether a value was sent that can't be compared with a limit, such as "12,000"."""
    is_empty = value is None or (isinstance(value, str) and not value.strip())
    return not is_empty and read_number(value) is None
