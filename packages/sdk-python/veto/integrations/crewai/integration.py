"""
CrewAI BaseTool integration for Veto.

Wraps CrewAI tools so every call is validated through ``veto.guard()`` before
execution, whichever function CrewAI runs.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any, Optional

from veto.core.tool_functions import wrap_tool_functions
from veto.integrations.guarded import guard_or_raise, return_unchanged

if TYPE_CHECKING:
    from veto.core.veto import Veto

try:
    from crewai.tools import BaseTool
except ImportError as import_error:
    BaseTool = None
    _CREWAI_IMPORT_ERROR: Optional[ImportError] = import_error
else:
    _CREWAI_IMPORT_ERROR = None


def _require_crewai() -> None:
    if _CREWAI_IMPORT_ERROR is not None:
        raise ImportError(
            "crewai is required for this integration. "
            "Install it with: pip install crewai"
        ) from _CREWAI_IMPORT_ERROR


def wrap_crewai_tools(veto: "Veto", tools: list[Any]) -> list[Any]:
    """
    Wrap CrewAI BaseTool instances with Veto validation.

    A call that a rule blocks, or that needs an approval, raises
    ``ToolCallDeniedError``. To wait for an approval in Veto Cloud, use
    ``veto.wrap(tools)`` instead.

    Args:
        veto: Initialized ``Veto`` instance.
        tools: CrewAI ``BaseTool`` instances.

    Returns:
        Copies of the tools whose functions are guarded.

    Raises:
        ImportError: If ``crewai`` is not installed.
    """
    _require_crewai()
    assert BaseTool is not None

    approve = partial(guard_or_raise, veto)
    return [
        wrap_tool_functions(tool, approve, return_unchanged) if isinstance(tool, BaseTool) else tool
        for tool in tools
    ]


__all__ = ["wrap_crewai_tools"]
