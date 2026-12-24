"""
Browser-Use integration for Veto.

Wraps browser-use's ``Tools`` class so that every browser action is checked
by Veto before it runs. It needs browser-use 0.7 or later, below 1.0: from 1.0
on, the agent drives the browser by writing Python, so there are no separate
actions to check.

The integration works by subclassing ``Tools`` and overriding ``act()`` —
the single dispatch point for all browser actions, built-in ones and the ones
you add with ``@tools.action``. When calls are checked by Veto Cloud, the
built-in actions are also synced to it for policy configuration.

Usage::

    from veto import Veto, VetoOptions
    from veto.integrations.browser_use import wrap_browser_use

    veto = await Veto.init(VetoOptions(api_key="your-key"))
    tools = await wrap_browser_use(veto)

    # Pass ``tools`` to a browser-use Agent — everything else works as normal.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from importlib.metadata import PackageNotFoundError, version
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from veto.core.veto import Veto

from veto.core.passed_arguments import describe_change, serialize
from veto.types.tool import ToolCall
from veto.utils.id import generate_tool_call_id
from veto.utils.plain import to_plain

logger = logging.getLogger("veto.integrations.browser_use")

# The most common browser-use actions, to build your own set from. Every action
# is checked when you don't pass a set.
DEFAULT_VALIDATED_ACTIONS: set[str] = {
    "navigate",
    "search",
    "click",
    "input",
    "extract",
    "scroll",
    "done",
}


def _describe_unusable_browser_use() -> str:
    install = "Install one that does with: pip install 'browser-use<1'"
    try:
        installed = version("browser-use")
    except PackageNotFoundError:
        return (
            "browser-use is required for this integration. "
            "Install it with: pip install 'browser-use<1'"
        )
    if int(installed.split(".")[0]) >= 1:
        return (
            f"wrap_browser_use() doesn't work with browser-use {installed}. From version 1.0 on, the "
            "agent drives the browser by writing Python, so there are no separate actions for Veto "
            f"to check. {install}"
        )
    return f"wrap_browser_use() needs browser-use 0.7 or later, and {installed} is installed. {install}"


async def wrap_browser_use(
    veto: "Veto",
    *,
    validated_actions: Optional[Collection[str]] = None,
    on_allow: Any = None,
    on_deny: Any = None,
) -> Any:
    """
    Create a browser-use ``Tools`` instance with Veto guardrails.

    Returns a drop-in replacement for ``browser_use.tools.service.Tools``
    that checks every browser action before it runs, including the ones you
    add with ``@tools.action``.

    When calls are checked by Veto Cloud, tool schemas are automatically
    extracted from the browser-use action registry and synced to it, so
    policies can be configured immediately via the Veto dashboard.

    Args:
        veto:
            An initialized ``Veto`` instance.
        validated_actions:
            Names of the only actions to check. Every other action then
            runs unchecked. Leave it out to check them all.
        on_allow:
            Optional async callback ``(action_name: str, params: dict) -> None``
            called when an action is allowed by Veto.
        on_deny:
            Optional async callback
            ``(action_name: str, params: dict, reason: str) -> None``
            called when an action is denied by Veto.

    Returns:
        A ``Tools`` instance with Veto validation injected into ``act()``.

    Raises:
        ImportError: If ``browser-use`` is not installed, or a version is
            that has no separate actions to check.

    Example::

        from veto import Veto, VetoOptions
        from veto.integrations.browser_use import wrap_browser_use
        from browser_use import Agent, BrowserSession, ChatGoogle

        veto = await Veto.init(VetoOptions(api_key="your-key"))
        tools = await wrap_browser_use(veto)

        agent = Agent(
            task="Search DuckDuckGo for 'best laptops 2025'",
            llm=ChatGoogle(model="gemini-2.5-flash"),
            tools=tools,
            browser_session=BrowserSession(),
        )
        await agent.run()
    """
    try:
        from browser_use.tools.service import Tools
        from browser_use.agent.views import ActionResult
    except ImportError as exc:
        raise ImportError(_describe_unusable_browser_use()) from exc

    class VetoTools(Tools):  # type: ignore[misc]
        """Browser-use Tools subclass with Veto validation on ``act()``."""

        async def act(
            self,
            action: Any,
            browser_session: Any,
            **kwargs: Any,
        ) -> Any:
            """
            Check *action* with Veto, then execute it.

            Denied actions return an ``ActionResult`` with an error message
            instead of executing.
            """
            # An action model has a field for its action, named after it.
            # browser-use runs the first one that has parameters.
            action_name, params = next(
                (
                    (name, params)
                    for name, params in action.model_dump(exclude_unset=True).items()
                    if params is not None
                ),
                ("", {}),
            )

            async def block(reason: str) -> Any:
                logger.info("BLOCKED %s: %s", action_name, reason)
                if on_deny is not None:
                    await on_deny(action_name, params, reason)
                return ActionResult(error=f"Action blocked by Veto: {reason}")

            if action_name and (not validated_actions or action_name in validated_actions):
                try:
                    arguments = params if isinstance(params, dict) else {"value": params}
                    complete = action.model_dump()[action_name]
                    if isinstance(params, dict) and isinstance(complete, dict):
                        # Rules also see the defaults for what the model left out.
                        arguments = {
                            name: value for name, value in complete.items() if value is not None or name in params
                        }
                    given = serialize(action.model_dump())
                    result = await veto.validate_tool_call(
                        ToolCall(
                            id=generate_tool_call_id(),
                            name=action_name,
                            arguments=arguments,
                        )
                    )

                    if not result.allowed:
                        return await block(result.validation_result.reason or "Policy violation")
                    else:
                        logger.info("ALLOWED %s", action_name)

                        if on_allow is not None:
                            await on_allow(action_name, params)

                        if not veto._only_records and serialize(action.model_dump()) != given:
                            return await block(describe_change(action_name))

                        checked = to_plain(arguments)
                        if result.final_arguments != checked:
                            changed = {
                                name: value
                                for name, value in result.final_arguments.items()
                                if name in params or name not in checked or checked[name] != value
                            }
                            action = type(action).model_validate({action_name: changed})

                except Exception as e:
                    logger.error("Error validating %s: %s", action_name, e)
                    return ActionResult(
                        error=f"Veto validation error: {e}",
                    )

            return await super().act(action, browser_session, **kwargs)

    # Instantiate the wrapped Tools
    tools = VetoTools()

    if veto._validation_mode != "cloud":
        return tools

    # Sync tool schemas to Veto Cloud.
    # browser-use's RegisteredAction has (name, description, param_model).
    # Veto's _register_tools_with_cloud() expects objects with
    # (name, description, args_schema) — SimpleNamespace bridges the gap.
    actions = tools.registry.registry.actions.values()
    shims = [
        SimpleNamespace(
            name=a.name,
            description=a.description,
            args_schema=a.param_model,
        )
        for a in actions
    ]
    await veto._register_tools_with_cloud(shims)

    logger.info("Registered %d browser-use tools with Veto Cloud", len(shims))

    return tools
