"""Top-level protect() API for one-step tool wrapping."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Literal, Optional, Protocol, TypeVar, cast, overload, runtime_checkable

from veto.core.tool_functions import get_tool_name, is_tool_set
from veto.core.veto import EMPTY_API_KEY_PROBLEM, Veto, VetoOptions, suggest_name
from veto.rules.policy_packs import get_built_in_policy_pack_names, load_policy_pack
from veto.rules.rule_files import describe_unapplied_budget, parse_rule_yaml
from veto.types.config import LogLevel, StreamLogMode

ProtectMode = Literal["strict", "log", "shadow"]


@runtime_checkable
class ToolLike(Protocol):
    name: str


T = TypeVar("T")


TOOL_PACK_HEURISTICS: list[dict[str, Any]] = [
    {
        "patterns": [
            "transfer",
            "payment",
            "balance",
            "withdraw",
            "deposit",
            "invoice",
            "refund",
            "charge",
            "payout",
            "wire",
            "bank",
            "fund",
            "money",
            "wallet",
        ],
        "pack": "@veto/financial",
    },
    {
        "patterns": [
            "navigate",
            "click",
            "goto",
            "browse",
            "scroll",
            "type_text",
            "fill_form",
            "screenshot",
            "open_url",
            "submit_form",
            "page",
            "tab",
            "browser",
        ],
        "pack": "@veto/browser-automation",
    },
    {
        "patterns": [
            "query",
            "sql",
            "database",
            "select",
            "insert",
            "table",
            "fetch_record",
            "read_record",
            "db",
            "collection",
            "document",
            "find",
            "aggregate",
        ],
        "pack": "@veto/data-access",
    },
    {
        "patterns": [
            "exec",
            "shell",
            "command",
            "terminal",
            "bash",
            "run_code",
            "write_file",
            "edit_file",
            "read_file",
            "delete_file",
            "mkdir",
            "code",
            "script",
        ],
        "pack": "@veto/coding-agent",
    },
    {
        "patterns": [
            "email",
            "send_email",
            "send_message",
            "notify",
            "sms",
            "slack",
            "message",
            "mail",
            "notification",
            "chat",
            "reply",
        ],
        "pack": "@veto/communication",
    },
    {
        "patterns": [
            "deploy",
            "publish",
            "release",
            "push",
            "rollback",
            "provision",
            "terraform",
            "kubernetes",
            "k8s",
            "docker",
            "helm",
            "ci_cd",
        ],
        "pack": "@veto/deployment",
    },
]


ProtectInitSource = Literal[
    "rules",
    "api_key",
    "empty_api_key",
    "endpoint",
    "config_dir",
    "local",
    "pack",
    "heuristic",
    "safe_defaults",
    "allow_all",
]


_OPTIONS = (
    "rules",
    "pack",
    "config_dir",
    "api_key",
    "endpoint",
    "validators",
    "mode",
    "log_level",
    "stream",
    "stream_mode",
    "session_id",
    "agent_id",
    "user_id",
    "role",
    "on_approval_required",
    "receipt_store",
    "safe_fallback",
    "budget",
    "costs",
)

#: Each instance with the validators it got, which have to stay alive because their ids are part of the key.
_instance_cache: dict[str, tuple[Veto, Optional[list[Any]]]] = {}


def _to_serializable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value

    if isinstance(value, dict):
        return {
            str(key): _to_serializable(item)
            for key, item in sorted(value.items(), key=lambda entry: str(entry[0]))
        }

    if isinstance(value, (list, tuple, set)):
        return [_to_serializable(item) for item in value]

    return repr(value)


def _stable_serialize(value: Any) -> str:
    return json.dumps(
        _to_serializable(value),
        sort_keys=True,
        separators=(",", ":"),
    )


def _to_tools_list(tools: Any) -> list[Any]:
    if isinstance(tools, (list, tuple)):
        return list(tools)
    if is_tool_set(tools):
        return [tool for tool in tools.values() if tool is not None]
    return [tools]


def _list_tool_names(tools: Any) -> list[str]:
    names = [get_tool_name(tool) or "" for tool in _to_tools_list(tools)]
    return [*names, *map(str, tools)] if is_tool_set(tools) else names


def _collect_heuristic_packs(tool_names: list[str]) -> list[str]:
    packs: set[str] = set()

    for name in map(str.lower, tool_names):
        for heuristic in TOOL_PACK_HEURISTICS:
            patterns = heuristic["patterns"]
            if any(pattern in name for pattern in patterns):
                packs.add(str(heuristic["pack"]))

    return sorted(packs)


def _has_local_policy_project() -> bool:
    veto_dir = Path.cwd() / "veto"
    return any(os.path.lexists(veto_dir / name) for name in ("veto.config.yaml", "rules"))


def _load_inline_rules_from_packs(
    pack_names: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    all_rules: list[dict[str, Any]] = []
    all_output_rules: list[dict[str, Any]] = []
    normalized_packs: list[str] = []

    for pack_name in pack_names:
        pack = load_policy_pack(pack_name, parse_rule_yaml)
        all_rules.extend(pack.get("rules") or [])
        all_output_rules.extend(pack.get("output_rules") or [])
        normalized_packs.append(pack["extends"])

    return all_rules, all_output_rules, sorted(set(normalized_packs))


def _build_init_decision(
    tool_names: list[str],
    options: dict[str, Any],
) -> tuple[ProtectInitSource, list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    rules = options.get("rules")
    if rules is not None:
        return "rules", rules, [], []

    if options.get("endpoint"):
        return "endpoint", [], [], []

    if "api_key" in options:
        is_empty = not str(options["api_key"] or "").strip()
        return "empty_api_key" if is_empty else "api_key", [], [], []

    if options.get("config_dir"):
        return "config_dir", [], [], []

    pack_name = options.get("pack")
    if isinstance(pack_name, str) and pack_name.strip() != "":
        rules_from_pack, output_rules_from_pack, normalized_packs = _load_inline_rules_from_packs([pack_name])
        return "pack", rules_from_pack, output_rules_from_pack, normalized_packs

    if _has_local_policy_project():
        return "local", [], [], []

    heuristic_packs = _collect_heuristic_packs(tool_names)
    if heuristic_packs:
        rules_from_pack, output_rules_from_pack, normalized_packs = _load_inline_rules_from_packs(heuristic_packs)
        return "heuristic", rules_from_pack, output_rules_from_pack, normalized_packs

    rules_from_pack, output_rules_from_pack, normalized_packs = _load_inline_rules_from_packs(["@veto/safe-defaults"])
    return "safe_defaults", rules_from_pack, output_rules_from_pack, normalized_packs


def _shorten_pack_name(name: str) -> str:
    return name[len("@veto/") :] if name.startswith("@veto/") else name


def _find_option_problems(options: dict[str, Any]) -> list[str]:
    problems = [
        f'protect() doesn\'t know the option "{name}". {suggest_name(name, _OPTIONS)}'
        for name in options
        if name not in _OPTIONS
    ]
    pack = options.get("pack")
    if pack is not None and not isinstance(pack, str):
        first = pack[0] if isinstance(pack, (list, tuple)) and pack else pack
        short_names = [_shorten_pack_name(name) for name in get_built_in_policy_pack_names()]
        problems.append(
            f"The pack option takes the name of one pack. It's {pack!r}. "
            f"{suggest_name(_shorten_pack_name(str(first)), short_names)}"
        )
    return problems


def _resolve_protect_mode(options: dict[str, Any], source: ProtectInitSource) -> Optional[ProtectMode]:
    raw_mode = options.get("mode")
    if raw_mode in ("strict", "log", "shadow"):
        return cast(ProtectMode, raw_mode)

    # These rules only warn. An option that wasn't understood may have held the real ones.
    if source == "safe_defaults" and not options.get("validators") and not _find_option_problems(options):
        return "log"

    return None


def _resolve_protect_log_level(options: dict[str, Any]) -> Optional[LogLevel]:
    if options.get("stream"):
        return "stream"

    raw_log_level = options.get("log_level")
    if isinstance(raw_log_level, str) and raw_log_level in {
        "debug",
        "info",
        "stream",
        "warn",
        "error",
        "silent",
    }:
        return cast(LogLevel, raw_log_level)

    # Fall back to VETO_LOG env var (recognizes ``stream`` and ``stream:verbose``).
    import os
    from veto.utils.logger import parse_env_log_setting

    env_setting = parse_env_log_setting(os.environ.get("VETO_LOG"))
    if env_setting is not None:
        return env_setting.level

    return None


def _resolve_protect_stream_mode(options: dict[str, Any]) -> Optional[StreamLogMode]:
    """Pull ``stream_mode`` from explicit options, then VETO_LOG env var."""
    explicit = options.get("stream_mode")
    if isinstance(explicit, str):
        if explicit in ("compact", "verbose"):
            return cast(StreamLogMode, explicit)
        return None
    if explicit is not None:
        return None

    import os
    from veto.utils.logger import parse_env_log_setting

    env_setting = parse_env_log_setting(os.environ.get("VETO_LOG"))
    if env_setting is not None and env_setting.stream_mode is not None:
        return env_setting.stream_mode
    return None


def _create_cache_key(
    options: dict[str, Any],
    source: ProtectInitSource,
    rules: list[dict[str, Any]],
    output_rules: list[dict[str, Any]],
    packs: list[str],
) -> str:
    reads_config = source in ("endpoint", "api_key", "config_dir", "local")
    payload = {
        "source": source,
        "config_dir": str(Path(options.get("config_dir") or "./veto").resolve()) if reads_config else None,
        "validators": [id(validator) for validator in options.get("validators") or ()],
        "problems": _find_option_problems(options),
        "environment": {name: value for name, value in os.environ.items() if name.startswith("VETO_")},
        "pack": options.get("pack"),
        "api_key": options.get("api_key"),
        "endpoint": options.get("endpoint"),
        "mode": _resolve_protect_mode(options, source),
        "log_level": _resolve_protect_log_level(options),
        "stream": options.get("stream"),
        "stream_mode": _resolve_protect_stream_mode(options),
        "session_id": options.get("session_id"),
        "agent_id": options.get("agent_id"),
        "user_id": options.get("user_id"),
        "role": options.get("role"),
        "packs": packs,
        "rules_fingerprint": _stable_serialize(rules),
        "output_rules_fingerprint": _stable_serialize(output_rules),
        "budget": options.get("budget"),
        "costs": options.get("costs"),
        "receipt_store": options.get("receipt_store"),
    }
    return _stable_serialize(payload)


def _create_allow_all_instance(options: dict[str, Any]) -> Veto:
    return Veto.from_rules(
        rules=[],
        output_rules=[],
        mode=options.get("mode"),
        log_level=_resolve_protect_log_level(options),
        stream_mode=_resolve_protect_stream_mode(options),
        session_id=options.get("session_id"),
        agent_id=options.get("agent_id"),
        user_id=options.get("user_id"),
        role=options.get("role"),
        api_key=options.get("api_key"),
        endpoint=options.get("endpoint"),
        on_approval_required=options.get("on_approval_required"),
        receipt_store=options.get("receipt_store"),
    )


def _should_emit_auto_apply_message(log_level: Optional[str]) -> bool:
    return log_level != "silent"


def _emit_auto_applied_pack_message(
    tools: list[T],
    source: ProtectInitSource,
    rules: list[dict[str, Any]],
    packs: list[str],
    log_level: Optional[str],
) -> None:
    if not _should_emit_auto_apply_message(log_level):
        return

    if source != "heuristic" or not packs:
        return

    print(f"[veto] Auto-applied policy packs: {', '.join(packs)}", file=sys.stderr)
    print(
        f"[veto] {len(rules)} rules active for {len(tools)} tools. "
        "Run 'npx --package veto-cli@latest veto test' for details.",
        file=sys.stderr,
    )


async def _initialize_veto(
    tool_names: list[str],
    options: dict[str, Any],
) -> tuple[Veto, ProtectInitSource, list[dict[str, Any]], list[str], bool]:
    source, inline_rules, inline_output_rules, packs = _build_init_decision(tool_names, options)
    cache_key = _create_cache_key(
        options,
        source,
        inline_rules,
        inline_output_rules,
        packs,
    )

    cached = _instance_cache.get(cache_key)
    if cached is not None:
        return cached[0], source, inline_rules, packs, True

    try:
        if source == "empty_api_key":
            instance = Veto._without_rules(
                EMPTY_API_KEY_PROBLEM,
                VetoOptions(
                    mode=options.get("mode"),
                    log_level=_resolve_protect_log_level(options),
                    stream_mode=_resolve_protect_stream_mode(options),
                    session_id=options.get("session_id"),
                    agent_id=options.get("agent_id"),
                    user_id=options.get("user_id"),
                    role=options.get("role"),
                    validators=options.get("validators"),
                    receipt_store=options.get("receipt_store"),
                ),
            )
        elif source in ("rules", "pack", "heuristic", "safe_defaults", "allow_all"):
            instance = Veto.from_rules(
                rules=inline_rules,
                output_rules=inline_output_rules,
                mode=_resolve_protect_mode(options, source),
                log_level=_resolve_protect_log_level(options),
                stream_mode=_resolve_protect_stream_mode(options),
                session_id=options.get("session_id"),
                agent_id=options.get("agent_id"),
                user_id=options.get("user_id"),
                role=options.get("role"),
                validators=options.get("validators"),
                api_key=options.get("api_key"),
                endpoint=options.get("endpoint"),
                on_approval_required=options.get("on_approval_required"),
                receipt_store=options.get("receipt_store"),
            )
        else:
            instance = await Veto.init(
                VetoOptions(
                    config_dir=options.get("config_dir"),
                    mode=options.get("mode"),
                    log_level=_resolve_protect_log_level(options),
                    stream_mode=_resolve_protect_stream_mode(options),
                    session_id=options.get("session_id"),
                    agent_id=options.get("agent_id"),
                    user_id=options.get("user_id"),
                    role=options.get("role"),
                    validators=options.get("validators"),
                    api_key=options.get("api_key"),
                    base_url=options.get("endpoint"),
                    on_approval_required=options.get("on_approval_required"),
                    receipt_store=options.get("receipt_store"),
                )
            )
        if options.get("safe_fallback") and instance.rules_load_error is not None:
            raise RuntimeError(instance.rules_load_error)
    except Exception as init_error:
        # By default, fail LOUD — silently degrading a security tool to
        # allow-all on a config typo or transient network blip is the
        # worst class of misbehaviour. Re-raise so the caller sees what
        # broke. Opt in to the legacy degrade-to-allow-all behaviour with
        # `protect(safe_fallback=True)` — it now emits an error-level
        # banner so it can't be missed.
        if options.get("safe_fallback"):
            print(
                "[veto] WARNING: Veto initialization failed — falling back "
                "to ALLOW-ALL because safe_fallback=True was set. Every "
                "tool call will be permitted with no policy enforcement. "
                f"Original error: {type(init_error).__name__}: {init_error}",
                file=sys.stderr,
            )
            instance = _create_allow_all_instance(options)
        else:
            raise

    for problem in _find_option_problems(options):
        instance._refuse_setting(problem)
    unapplied_budget = describe_unapplied_budget(options, "protect()")
    if unapplied_budget is not None:
        instance._logger.warn(unapplied_budget)

    _instance_cache[cache_key] = (instance, options.get("validators"))
    return instance, source, inline_rules, packs, False


@overload
async def protect(tools: list[T], **kwargs: Any) -> list[T]:
    ...


@overload
async def protect(tools: T, **kwargs: Any) -> T:
    ...


async def protect(tools: Any, **kwargs: Any) -> Any:
    """Wrap tools with Veto in one call.

    Takes a list of tools, one tool, or a dict of tools under the names your app
    calls them by, and returns them in the same shape.

    Supported kwargs mirror TypeScript ProtectOptions, plus `validators`. Strict
    mode raises `TypeError` for one that Veto doesn't know. The Python SDK doesn't
    apply `budget` and `costs`, and says so in the startup log.
    """

    normalized_options = dict(kwargs)
    if normalized_options.get("validators") is not None:
        normalized_options["validators"] = list(normalized_options["validators"])

    tool_list = _to_tools_list(tools)
    instance, source, inline_rules, packs, from_cache = await _initialize_veto(
        _list_tool_names(tools), normalized_options
    )

    if not from_cache:
        _emit_auto_applied_pack_message(
            tools=tool_list,
            source=source,
            rules=inline_rules,
            packs=packs,
            log_level=_resolve_protect_log_level(normalized_options),
        )

    if isinstance(tools, (list, tuple)):
        return instance.wrap(tool_list)
    if is_tool_set(tools):
        return instance.wrap(tools)

    return instance.wrap_tool(tools)


def _reset_protect_cache_for_tests() -> None:
    _instance_cache.clear()


__all__ = ["protect"]
