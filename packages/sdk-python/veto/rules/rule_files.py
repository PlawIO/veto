"""Reads the config and the rule files of a veto/ folder.

Nothing here is skipped quietly. Whatever can't be used comes back as a sentence
that names the file and says how to fix it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from veto.rules.policy_packs import resolve_policy_pack_extends
from veto.rules.rule_problems import (
    RuleProblems,
    find_policy_problems,
    find_rule_problems,
    find_unapplied_settings,
)
from veto.utils.logger import Logger

_HOW_TO_HAVE_NO_RULES = (
    'If you want none, add a .yaml file there with version: "1.0" and rules: [].'
)
_YAML_SUFFIXES = (".yaml", ".yml")
_SWITCHES = {"yes": True, "on": True, "no": False, "off": False}


class UnusableConfigError(ValueError):
    """Says why veto.config.yaml can't be used."""


@dataclass
class RuleFile(RuleProblems):
    rules: list[Any] = field(default_factory=list)
    output_rules: list[Any] = field(default_factory=list)


@dataclass
class LoadedRuleFiles(RuleFile):
    """Has one sentence for each file or folder that can't be used."""

    #: Says why there was no rule file to read. Fine only when a server holds the rules.
    no_rule_files: Optional[str] = None


def display_path(path: Path) -> str:
    """The path as the person who has to fix the file would write it."""
    try:
        return str(path.relative_to(Path.cwd()))
    except (ValueError, OSError):
        return str(path)


def _describe_read_error(path: Path, error: Exception) -> str:
    name = display_path(path)
    if isinstance(error, FileNotFoundError):
        if path.is_symlink():
            return f"{name} is a link to something that isn't there."
        return f"{name} doesn't exist."
    if isinstance(error, PermissionError):
        return f"{name} can't be read: Veto has no permission."
    if isinstance(error, NotADirectoryError):
        return f"{name} isn't a folder."
    return f"{name} can't be read: {getattr(error, 'strerror', None) or error}"


@lru_cache(maxsize=None)
def _get_loader(words_are_text: bool) -> Any:
    try:
        import yaml
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            "Veto needs PyYAML to read its config and rule files. "
            "Install it with pip install pyyaml."
        ) from exc

    prefix = "tag:yaml.org,2002:"

    class Loader(yaml.SafeLoader):
        """Reads YAML the way the TypeScript SDK does.

        PyYAML keeps the last of two equal keys, so a second ``rules:`` would
        drop the first. It also turns 17:00, 2026-12-24 and the country code NO
        into numbers, dates and false, which no argument ever equals.
        """

        def compose_mapping_node(self, anchor: Any) -> Any:
            node = super().compose_mapping_node(anchor)
            seen = set()
            for key, _ in node.value:
                if not isinstance(key, yaml.ScalarNode) or key.tag == f"{prefix}merge":
                    continue
                if (key.tag, key.value) in seen:
                    raise yaml.composer.ComposerError(
                        None, None, f'"{key.value}" is there twice', key.start_mark
                    )
                seen.add((key.tag, key.value))
            return node

    replaced = {f"{prefix}{name}" for name in ("timestamp", "int", "float")}
    if words_are_text:
        replaced.add(f"{prefix}bool")
    Loader.yaml_implicit_resolvers = {
        first: [(tag, pattern) for tag, pattern in resolvers if tag not in replaced]
        for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    if words_are_text:
        Loader.add_implicit_resolver(
            f"{prefix}bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
        )
    Loader.add_implicit_resolver(
        f"{prefix}int",
        re.compile(r"^[-+]?(?:0b[01_]+|0x[0-9a-fA-F_]+|0[0-7_]*|[1-9][0-9_]*)$"),
        list("-+0123456789"),
    )
    Loader.add_implicit_resolver(
        f"{prefix}float",
        re.compile(
            r"^(?:[-+]?(?:[0-9][0-9_]*(?:\.[0-9_]*)?|\.[0-9_]+)(?:[eE][-+]?[0-9]+)?"
            r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"
        ),
        list("-+.0123456789"),
    )
    return Loader


def _parse_yaml(content: str, *, words_are_text: bool = False) -> Any:
    loader = _get_loader(words_are_text)(content)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def parse_rule_yaml(content: str) -> Any:
    """Parse a rule file, where words such as NO are text."""
    return _parse_yaml(content, words_are_text=True)


def _describe_yaml_error(error: Exception) -> str:
    mark = getattr(error, "problem_mark", None)
    problem = getattr(error, "problem", None)
    if mark is None or problem is None:
        return f"isn't valid YAML: {str(error).splitlines()[0]}."
    return f"isn't valid YAML: {problem} at line {mark.line + 1}, column {mark.column + 1}."


def read_config_file(path: Path) -> Optional[dict[str, Any]]:
    """Read veto.config.yaml. Returns None when there is none, and raises when it can't be used."""
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        if not path.is_symlink():
            return None
        raise UnusableConfigError(_describe_read_error(path, error)) from error
    except (OSError, UnicodeError) as error:
        raise UnusableConfigError(_describe_read_error(path, error)) from error

    try:
        config = _parse_yaml(content)
    except ModuleNotFoundError as error:
        raise UnusableConfigError(f"{display_path(path)} can't be read. {error}") from error
    except Exception as error:
        raise UnusableConfigError(f"{display_path(path)} {_describe_yaml_error(error)}") from error

    if config is None:
        return {}
    if not isinstance(config, dict):
        raise UnusableConfigError(f"{display_path(path)} must hold settings such as mode: strict.")
    return config


def _find_rule_files(rules_dir: Path, recursive: bool) -> tuple[list[Path], list[str], list[str]]:
    rule_files: list[Path] = []
    other_files: list[str] = []
    problems: list[str] = []
    seen: list[str] = []

    def visit(folder: Path) -> None:
        try:
            real = os.path.realpath(folder)
            if real in seen or (seen and seen[0].startswith(real + os.sep)):
                return
            seen.append(real)
            entries = sorted(os.listdir(folder))
        except OSError as error:
            problems.append(_describe_read_error(folder, error))
            return

        for entry in entries:
            # Emacs leaves `.#name` links next to a file that is being edited, and
            # macOS leaves `._name` files next to one it copied.
            if entry.startswith((".#", "._")) or entry == "veto.config.yaml":
                continue
            path = folder / entry
            suffix = path.suffix.lower()
            try:
                is_folder = path.stat() and path.is_dir()
            except OSError as error:
                if suffix in _YAML_SUFFIXES or suffix == "":
                    problems.append(_describe_read_error(path, error))
                continue

            if is_folder:
                if recursive:
                    visit(path)
            elif suffix in _YAML_SUFFIXES:
                rule_files.append(path)
            else:
                other_files.append(entry)

    visit(rules_dir)
    return rule_files, other_files, problems


def _describe_no_rule_files(rules_dir: Path, other_files: list[str]) -> str:
    others = (
        f" It has {', '.join(other_files[:3])}, but Veto only reads files ending in .yaml or .yml."
        if other_files
        else " Veto reads files ending in .yaml or .yml."
    )
    return f"{display_path(rules_dir)} has no rule files.{others} {_HOW_TO_HAVE_NO_RULES}"


def _read_switches(rules: Any) -> None:
    """``enabled: no`` works in PyYAML, so it has to keep working where NO is text."""
    for rule in rules if isinstance(rules, list) else ():
        if isinstance(rule, dict) and isinstance(rule.get("enabled"), str):
            rule["enabled"] = _SWITCHES.get(rule["enabled"].lower(), rule["enabled"])


def read_rule_file(path: Path, logger: Logger) -> RuleFile:
    """Read one rule file, and say what is wrong with it."""
    name = display_path(path)

    def in_file(problems: list[str]) -> list[str]:
        return [f"{name}: {problem}" for problem in problems]

    def checked(rules: Any, output_rules: Any, found: RuleProblems) -> RuleFile:
        return RuleFile(
            problems=in_file(found.problems),
            local_problems=in_file(found.local_problems),
            rules=rules if isinstance(rules, list) else [],
            output_rules=output_rules if isinstance(output_rules, list) else [],
        )

    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        return RuleFile(problems=[_describe_read_error(path, error)])

    try:
        parsed = parse_rule_yaml(content)
    except ModuleNotFoundError as error:
        return RuleFile(problems=[f"{name} can't be read. {error}"])
    except Exception as error:
        return RuleFile(problems=[f"{name} {_describe_yaml_error(error)}"])

    if parsed is None:
        return RuleFile(
            problems=in_file(
                ['The file is empty. Add your rules, or write version: "1.0" and rules: [] if you want none.']
            )
        )
    if not isinstance(parsed, (dict, list)):
        return RuleFile(problems=in_file(["This isn't a list of rules."]))

    if isinstance(parsed, dict) and "id" in parsed and not {"rules", "output_rules"} & parsed.keys():
        parsed = [parsed]
    if isinstance(parsed, list):
        _read_switches(parsed)
        return checked(parsed, [], find_rule_problems(parsed))

    _read_switches(parsed.get("rules"))
    _read_switches(parsed.get("output_rules"))
    policy = parsed
    if "extends" in parsed:
        try:
            policy = resolve_policy_pack_extends(parsed, name, parse_rule_yaml)
        except ValueError as error:
            return RuleFile(problems=in_file([str(error)]))

    found = find_policy_problems(policy)
    own, from_pack = find_unapplied_settings(parsed, policy)
    for warning in from_pack:
        logger.warn(warning)
    found.problems.extend(own)
    return checked(policy.get("rules"), policy.get("output_rules"), found)


def _summarize(problems: list[str]) -> list[str]:
    """The first problem of a file, and how many more it has."""
    if len(problems) < 2:
        return problems
    return [f"{problems[0]} ({len(problems) - 1} more in this file)"]


def load_rule_files(rules_dir: Path, recursive: bool, logger: Logger) -> LoadedRuleFiles:
    """Read every rule file in the folder. Rules come only from files that aren't rejected."""
    loaded = LoadedRuleFiles()
    try:
        rules_dir.stat()
    except FileNotFoundError as error:
        if rules_dir.is_symlink():
            loaded.problems.append(_describe_read_error(rules_dir, error))
        else:
            loaded.no_rule_files = f"{display_path(rules_dir)} doesn't exist. {_HOW_TO_HAVE_NO_RULES}"
        return loaded
    except OSError as error:
        loaded.problems.append(_describe_read_error(rules_dir, error))
        return loaded

    rule_files, other_files, loaded.problems = _find_rule_files(rules_dir, recursive)
    if not rule_files and not loaded.problems:
        loaded.no_rule_files = _describe_no_rule_files(rules_dir, other_files)

    for path in rule_files:
        file = read_rule_file(path, logger)
        loaded.problems.extend(_summarize(file.problems))
        loaded.local_problems.extend(_summarize(file.local_problems))
        if not file.problems:
            loaded.rules.extend(file.rules)
            loaded.output_rules.extend(file.output_rules)

    return loaded
