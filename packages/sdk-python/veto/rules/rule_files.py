"""Reads the config and the rule files of a veto/ folder.

Nothing here is skipped quietly. Whatever can't be used comes back as a sentence
that names the file and says how to fix it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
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
    keep_usable_rules,
)
from veto.utils.logger import Logger

_HOW_TO_HAVE_NO_RULES = (
    'If you want none, add a .yaml file there with version: "1.0" and rules: [].'
)
_YAML_SUFFIXES = (".yaml", ".yml")
#: What ``veto init`` writes next to the rules folder. The rules can be in that same folder.
_SETTINGS_FILES = ("veto.config.yaml", "mcp.config.yaml")
_LOOKS_LIKE_RULES = re.compile(r"\.ya?ml\.|\.json$", re.IGNORECASE)
_SWITCHES = {"yes": True, "on": True, "no": False, "off": False}


class UnusableConfigError(ValueError):
    """Says why veto.config.yaml can't be used."""


@dataclass
class RuleFile(RuleProblems):
    """Has only the rules that can be used."""

    rules: list[Any] = field(default_factory=list)
    output_rules: list[Any] = field(default_factory=list)
    #: False only when the file surely has none.
    may_have_output_rules: bool = True
    #: True for a file that holds policy tests and no rules.
    is_test_file: bool = False


@dataclass
class LoadedRuleFiles(RuleProblems):
    """Has one sentence for each file or folder that can't be used."""

    rules: list[Any] = field(default_factory=list)
    output_rules: list[Any] = field(default_factory=list)
    #: The same for files without output rules. Veto Cloud holds the rules for calls, so there they don't matter.
    input_problems: list[str] = field(default_factory=list)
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


def find_config_problems(config: Mapping[str, Any], path: Path) -> list[str]:
    """Say which settings in veto.config.yaml look like rules but aren't read, so the rules in them wouldn't apply."""
    name = display_path(path)
    rules = config.get("rules")
    problems: list[str] = []

    if isinstance(rules, list):
        problems.append(f'{name}: "rules" can\'t be a list here. Move the rules to a .yaml file in the rules folder.')
    elif isinstance(rules, dict):
        problems.extend(
            f'{name}: "rules.{key}" isn\'t a setting. Veto reads rules.directory and rules.recursive.'
            for key in rules
            if key not in ("directory", "recursive")
        )
    elif rules is not None:
        problems.append(f'{name}: "rules" has to be a group of settings, such as directory: "./rules".')

    problems.extend(
        f'{name}: "{key}" isn\'t read here. '
        'Add a file with version: "1.0" and extends: "@veto/..." to the rules folder.'
        for key in ("packs", "pack", "extends")
        if config.get(key) is not None
    )
    return problems


def describe_unapplied_budget(settings: Mapping[str, Any], place: str) -> Optional[str]:
    """Say that a budget written for the TypeScript SDK limits nothing here, or return None without one."""
    names = [f'"{name}"' for name in ("budget", "costs") if settings.get(name) is not None]
    if not names:
        return None
    return (
        f"The Python SDK doesn't apply {' and '.join(names)} from {place}, so your tools can spend any amount. "
        "To stop a large payment, write a rule that limits the amount."
    )


def locate_rules(config_dir: Path, config: Mapping[str, Any]) -> tuple[Path, bool]:
    """The folder that holds the rule files, and whether to look in the folders inside it."""
    settings = config.get("rules")
    if not isinstance(settings, dict):
        settings = {}
    directory = settings.get("directory")
    if not isinstance(directory, str) or not directory.strip():
        directory = "rules"
    return Path(os.path.normpath(config_dir / directory)), settings.get("recursive") is not False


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
            if entry.startswith((".#", "._")) or entry in _SETTINGS_FILES:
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

    def checked(rules: Any, output_rules: Any, found: RuleProblems, **more: bool) -> RuleFile:
        usable = ([], []) if found.is_malformed else keep_usable_rules(rules, output_rules)
        return RuleFile(
            problems=in_file(found.problems),
            local_problems=in_file(found.local_problems),
            is_malformed=found.is_malformed,
            rules=usable[0],
            output_rules=usable[1],
            **more,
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
        return RuleFile(
            problems=[f"{name} {_describe_yaml_error(error)}"],
            may_have_output_rules="output_rules" in content,
        )

    if not isinstance(parsed, (dict, list)):
        return RuleFile(
            problems=in_file(
                ['The file is empty. Add your rules, or write version: "1.0" and rules: [] if you want none.']
                if parsed is None
                else ["This isn't a list of rules."]
            ),
            may_have_output_rules=False,
        )

    if isinstance(parsed, dict) and "id" in parsed and not {"rules", "output_rules"} & parsed.keys():
        parsed = [parsed]
    if isinstance(parsed, list):
        _read_switches(parsed)
        return checked(parsed, [], find_rule_problems(parsed), may_have_output_rules=False)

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
    has_rules = any(key in parsed for key in ("rules", "output_rules", "extends"))
    return checked(
        policy.get("rules"),
        policy.get("output_rules"),
        found,
        may_have_output_rules=bool(policy.get("output_rules")) if "extends" in parsed else "output_rules" in parsed,
        is_test_file=isinstance(parsed.get("suite"), str) and isinstance(parsed.get("tests"), list) and not has_rules,
    )


def _summarize(problems: list[str]) -> list[str]:
    """The first problem of a file, and how many more it has."""
    if len(problems) < 2:
        return problems
    return [f"{problems[0]} ({len(problems) - 1} more in this file)"]


def load_rule_files(rules_dir: Path, recursive: bool, logger: Logger) -> LoadedRuleFiles:
    """Read every rule file in the folder. Rules that can't be used are left out."""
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

    paths, other_files, loaded.problems = _find_rule_files(rules_dir, recursive)
    files = [file for file in (read_rule_file(path, logger) for path in paths) if not file.is_test_file]
    if not files and not loaded.problems:
        loaded.no_rule_files = _describe_no_rule_files(rules_dir, other_files)

    for file in files:
        problems = loaded.problems if file.may_have_output_rules else loaded.input_problems
        problems.extend(_summarize(file.problems))
        loaded.local_problems.extend(_summarize(file.local_problems))
        loaded.rules.extend(file.rules)
        loaded.output_rules.extend(file.output_rules)

    ignored = [name for name in other_files if _LOOKS_LIKE_RULES.search(name)]
    if ignored and loaded.no_rule_files is None:
        logger.warn(f"Veto only reads rule files ending in .yaml or .yml, so it ignores {', '.join(ignored)}.")
    return loaded
