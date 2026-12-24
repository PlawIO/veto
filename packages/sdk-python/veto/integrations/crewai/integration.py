"""
CrewAI integration for Veto.

Wraps CrewAI tools so every call is validated through ``veto.guard()`` before
execution, whichever function CrewAI runs.
"""

from __future__ import annotations

import logging
from functools import partial
from typing import TYPE_CHECKING, Any, Optional

from veto.core.tool_functions import UncheckableToolError, wrap_tool_functions
from veto.integrations.guarded import guard_or_raise, return_unchanged

if TYPE_CHECKING:
    from veto.core.veto import Veto

logger = logging.getLogger("veto.integrations.crewai")

try:
    import crewai  # noqa: F401
except ImportError as import_error:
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
    Wrap CrewAI tools with Veto validation.

    A call that a rule blocks, or that needs an approval, raises
    ``ToolCallDeniedError``. To wait for an approval in Veto Cloud, use
    ``veto.wrap(tools)`` instead.

    Args:
        veto: Initialized ``Veto`` instance.
        tools: The tools you give an agent, such as ``BaseTool`` and
            ``CrewStructuredTool`` instances.

    Returns:
        Copies of the tools whose functions are guarded.

    Raises:
        ImportError: If ``crewai`` is not installed.
        UncheckableToolError: In strict mode, if Veto can't check a tool. Log
            and shadow modes warn.
    """
    _require_crewai()
    return [_wrap(veto, tool) for tool in tools]


def _wrap(veto: "Veto", tool: Any) -> Any:
    try:
        return wrap_tool_functions(tool, partial(guard_or_raise, veto), return_unchanged)
    except UncheckableToolError as error:
        if error.runs_here and not getattr(veto, "_only_records", False):
            raise
        logger.warning("%s", error)
        return tool


__all__ = ["wrap_crewai_tools"]
