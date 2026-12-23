"""The built-in policy packs, and how a rule file extends one."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional

_PACK_FILE_NAMES = {
    "@veto/safe-defaults": "safe-defaults.yaml",
    "@veto/coding-agent": "coding-agent.yaml",
    "@veto/crypto-trading": "crypto-trading.yaml",
    "@veto/financial": "financial.yaml",
    "@veto/browser-automation": "browser-automation.yaml",
    "@veto/data-access": "data-access.yaml",
    "@veto/communication": "communication.yaml",
    "@veto/deployment": "deployment.yaml",
    "@veto/economic-agent": "economic-agent.yaml",
    "@veto/soc2-lite": "soc2-lite.yaml",
    "@veto/hipaa-lite": "hipaa-lite.yaml",
    "@veto/eu-ai-act-starter": "eu-ai-act-starter.yaml",
}

_PACKS_DIR = Path(__file__).resolve().parent.parent / "packs"

ParseYaml = Callable[[str], Any]


def get_built_in_policy_pack_names() -> list[str]:
    return list(_PACK_FILE_NAMES)


def normalize_policy_pack_name(pack_name: str) -> str:
    trimmed = pack_name.strip()
    return trimmed if trimmed.startswith("@veto/") else f"@veto/{trimmed}"


def load_policy_pack(pack_name: str, parse_yaml: ParseYaml) -> dict[str, Any]:
    """Read a built-in pack, with its full name under ``extends``."""
    name = normalize_policy_pack_name(pack_name)
    file_name = _PACK_FILE_NAMES.get(name)
    if file_name is None:
        available = ", ".join(get_built_in_policy_pack_names())
        raise ValueError(f'Unknown policy pack "{pack_name}". Available packs: {available}')

    path = _PACKS_DIR / file_name
    if not path.exists():
        raise ValueError(f'Policy pack "{name}" is bundled but missing at {path}')

    pack = parse_yaml(path.read_text(encoding="utf-8"))
    if not isinstance(pack, dict):
        raise ValueError(f'Policy pack "{name}" at {path} is not a valid YAML object')
    return {**pack, "extends": name}


def _get_rule_id(rule: Any) -> Optional[str]:
    rule_id = rule.get("id") if isinstance(rule, dict) else None
    return rule_id if isinstance(rule_id, str) else None


def _merge_rules_by_id(base_rules: list[Any], user_rules: list[Any]) -> list[Any]:
    merged = list(base_rules)
    positions: dict[str, int] = {}
    for index, rule in enumerate(merged):
        rule_id = _get_rule_id(rule)
        if rule_id is not None:
            positions.setdefault(rule_id, index)

    for rule in user_rules:
        rule_id = _get_rule_id(rule)
        if rule_id is not None and rule_id in positions:
            merged[positions[rule_id]] = rule
            continue
        merged.append(rule)
        if rule_id is not None:
            positions[rule_id] = len(merged) - 1

    return merged


def resolve_policy_pack_extends(
    policy: dict[str, Any], source: str, parse_yaml: ParseYaml
) -> dict[str, Any]:
    """Add the rules of the pack a policy extends. A rule with the same id replaces the pack's."""
    pack_name = policy.get("extends")
    if not isinstance(pack_name, str) or not pack_name.strip():
        raise ValueError(
            f'Invalid "extends" value in {source}. '
            'Expected a non-empty string like "@veto/coding-agent".'
        )
    for name in ("rules", "output_rules"):
        if policy.get(name) is not None and not isinstance(policy[name], list):
            raise ValueError(f'"{name}" must be a list. Start each rule with a dash.')

    pack = load_policy_pack(pack_name, parse_yaml)
    merged = {**pack, **policy, "extends": pack["extends"]}
    for name in ("rules", "output_rules"):
        if name in merged:
            merged[name] = _merge_rules_by_id(pack.get(name) or [], policy.get(name) or [])
    return merged
