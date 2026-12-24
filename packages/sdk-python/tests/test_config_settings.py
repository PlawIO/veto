"""Settings that Veto doesn't apply, and files next to the rules that hold no rules."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from veto import Veto, VetoOptions, protect
from veto.cli import main
from veto.cloud.types import ValidationResponse
from veto.core.protect import _reset_protect_cache_for_tests
from veto.testing.runner import run_tests

RULES = """version: "1.0"
rules:
  - id: stop-send
    name: Stop send
    action: block
    tools: [send]
"""
NO_RULES = 'version: "1.0"\nrules: []\n'
OUTPUT_RULES = """output_rules:
  - id: stop-secrets
    name: Stop secrets
    action: block
    output_conditions:
      - {field: output, operator: contains, value: secret}
"""
TESTS = "suite: Sending\ntests:\n  - {id: stops-send, tool: send, expect: {decision: deny}}\n"


class Project:
    def __init__(self, root: Path) -> None:
        self.folder = root / "veto"

    def write(self, name: str, content: str) -> None:
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def configure(self, settings: str = "", checked_by: str = "local") -> None:
        self.write(
            "veto.config.yaml",
            f'version: "1.0"\nmode: strict\nvalidation:\n  mode: {checked_by}\n{settings}',
        )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    for name in ("VETO_API_KEY", "VETO_API_URL", "VETO_MODE", "VETO_LOG", "VETO_LOG_LEVEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    _reset_protect_cache_for_tests()
    return Project(tmp_path)


async def create(**options: Any) -> Veto:
    """With a server that lets every call run, for the tests in Cloud mode."""
    veto = await Veto.init(VetoOptions(**{"log_level": "warn", **options}))
    veto._cloud_client = MagicMock(
        validate=AsyncMock(return_value=ValidationResponse(decision="allow")),
        fetch_policy=AsyncMock(return_value=None),
    )
    return veto


async def decide(veto: Veto, tool: str = "send") -> tuple[str, str]:
    result = await veto.guard(tool, {})
    return result.decision, result.reason or ""


class Pay:
    name = "pay"
    description = "Pays"

    def __init__(self) -> None:
        self.calls = 0

    async def handler(self, arguments: dict[str, Any]) -> str:
        self.calls += 1
        return "paid"


@pytest.mark.parametrize(
    ("settings", "named"),
    [
        ({"budget": {"max": 50}, "costs": {"pay": 60}}, '"budget" and "costs"'),
        ({"budget": {"max": 50}}, '"budget"'),
        ({}, None),
    ],
)
@pytest.mark.parametrize("place", ["protect()", "veto/veto.config.yaml"])
async def test_says_at_startup_that_it_does_not_apply_a_budget(
    project: Project, capsys: pytest.CaptureFixture[str], place: str, settings: dict[str, Any], named: Any
) -> None:
    in_config = place != "protect()"
    project.configure("".join(f"{name}: {json.dumps(value)}\n" for name, value in settings.items() if in_config))
    project.write("rules/none.yaml", NO_RULES)
    pay = Pay()

    options = {} if in_config else settings
    [checked] = await protect([pay], log_level="warn", **options)
    await protect([pay], log_level="warn", **options)

    assert await checked.handler({"cost": 60}) == "paid"
    printed = "".join(capsys.readouterr())
    assert printed.count("The Python SDK doesn't apply") == (0 if named is None else 1)
    if named is not None:
        assert f"The Python SDK doesn't apply {named} from {place}, so" in printed


NOT_READ = {
    "a list of rules": (
        "rules:\n  - {id: stop-send, name: Stop send, action: block, tools: [send]}\n",
        ['"rules" can\'t be a list here', "rules folder"],
    ),
    "a path under rules": ("rules: ./policies\n", ['"rules" has to be a group of settings', 'directory: "./rules"']),
    "an unknown setting under rules": (
        "rules:\n  directory: ./rules\n  path: ./policies\n",
        ['"rules.path" isn\'t a setting', "rules.directory and rules.recursive"],
    ),
    "packs": ('packs: ["@veto/financial"]\n', ['"packs" isn\'t read here', 'extends: "@veto/']),
    "pack": ('pack: "@veto/financial"\n', ['"pack" isn\'t read here', 'extends: "@veto/']),
    "extends": ('extends: "@veto/financial"\n', ['"extends" isn\'t read here', 'extends: "@veto/']),
}


@pytest.mark.parametrize("setting", NOT_READ)
async def test_refuses_rules_in_the_config_that_it_does_not_read(project: Project, setting: str) -> None:
    settings, says = NOT_READ[setting]
    project.configure(settings)
    project.write("rules/none.yaml", NO_RULES)

    decision, reason = await decide(await create(log_level="silent"))

    assert decision == "deny"
    for phrase in ["veto/veto.config.yaml", *says]:
        assert phrase in reason


@pytest.mark.parametrize("setting", NOT_READ)
async def test_only_warns_about_rules_in_the_config_when_veto_cloud_decides(
    project: Project, capsys: pytest.CaptureFixture[str], setting: str
) -> None:
    settings, says = NOT_READ[setting]
    project.configure(settings, checked_by="cloud")
    project.write("rules/none.yaml", NO_RULES)

    veto = await create(api_key="k")

    assert (await decide(veto))[0] == "allow"
    printed = "".join(capsys.readouterr())
    for phrase in ["Veto Cloud decides which calls run", "veto/veto.config.yaml", *says]:
        assert phrase in printed


@pytest.mark.parametrize(
    "settings",
    [
        "rules:\n",
        "rules:\n  directory: ./rules\n  recursive: true\n",
        "cloud:\n  timeout: 30000\n  retries: 2\n  retryDelay: 1000\nlogging:\n  level: info\n",
        "studio:\n  workspace:\n    includeTests: false\n",
    ],
)
async def test_keeps_reading_the_settings_that_configs_have(project: Project, settings: str) -> None:
    project.configure(settings)
    project.write("rules/send.yaml", RULES)

    veto = await create(log_level="silent")

    assert await decide(veto) == ("deny", "Matched rule: Stop send")
    assert (await decide(veto, "read"))[0] == "allow"


@pytest.mark.parametrize("pack", [None, "@veto/financial"])
async def test_loads_the_project_that_veto_init_writes(project: Project, pack: Any) -> None:
    root = project.folder.parent
    assert main(["init", "--directory", str(root), *(["--pack", pack] if pack else [])]) == 0

    veto = await create(log_level="silent")

    assert veto.rules_load_error is None
    assert veto._rules.all_rules


async def test_reads_only_the_rules_in_a_folder_that_also_holds_the_config(project: Project) -> None:
    project.configure("rules:\n  directory: .\n")
    project.write("send.yaml", RULES)
    project.write("mcp.config.yaml", 'version: "1.0"\nupstreams: []\n')
    project.write("tests/sending.yaml", TESTS)

    veto = await create(log_level="silent")

    assert await decide(veto) == ("deny", "Matched rule: Stop send")
    assert (await decide(veto, "read"))[0] == "allow"


@pytest.mark.parametrize(
    ("name", "content", "says"),
    [
        ("tests/sending.yaml", TESTS, "has no rule files"),
        ("tests/sending.yaml", TESTS + RULES, "veto/tests/sending.yaml"),
        ("tests/sending.yaml", TESTS + OUTPUT_RULES, "veto/tests/sending.yaml"),
        ("tests/sending.yaml", f'{TESTS}extends: "@veto/financial"\n', "veto/tests/sending.yaml"),
        ("tests/sending.yaml", "suite: Sending\ntests: later\n", "veto/tests/sending.yaml"),
        ("servers.yaml", 'version: "1.0"\nupstreams: []\n', '"upstreams"'),
    ],
)
async def test_skips_nothing_else_next_to_the_rules(
    project: Project, name: str, content: str, says: str
) -> None:
    project.configure("rules:\n  directory: .\n")
    project.write(name, content)

    decision, reason = await decide(await create(log_level="silent"))

    assert decision == "deny"
    assert says in reason


@pytest.mark.parametrize(
    ("settings", "name"),
    [
        ("", "rules/send.yaml"),
        ("rules:\n  directory: ./policies\n", "policies/nested/send.yaml"),
        ("rules:\n  directory: .\n  recursive: false\n", "send.yaml"),
    ],
)
def test_policy_tests_use_the_rules_folder_from_the_config(project: Project, settings: str, name: str) -> None:
    project.configure(settings)
    project.write(name, RULES)
    project.write("tests/sending.yaml", TESTS)
    if name != "rules/send.yaml":
        project.write("rules/old.yaml", RULES.replace("send", "read"))

    result = run_tests(str(project.folder / "tests"), str(project.folder), quiet=True)

    assert (result.passed, result.failed) == (1, 0)


def test_policy_tests_need_a_config_that_veto_can_use(project: Project) -> None:
    project.configure('packs: ["@veto/financial"]\n')
    project.write("rules/send.yaml", RULES)
    project.write("tests/sending.yaml", TESTS)

    with pytest.raises(ValueError, match='"packs" isn\'t read here'):
        run_tests(str(project.folder / "tests"), str(project.folder), quiet=True)


UNUSED_FILES = {
    "no version": RULES.replace('version: "1.0"\n', ""),
    "broken YAML": 'version: "1.0"\nrules: [\n',
    "empty": "# version: 1.0\n",
}
FILES_WITH_OUTPUT_RULES = {
    "no version": OUTPUT_RULES,
    "broken YAML": f"{OUTPUT_RULES}rules: [\n",
}


@pytest.mark.parametrize("file", UNUSED_FILES)
async def test_an_old_rule_file_only_gives_a_warning_when_veto_cloud_decides(
    project: Project, capsys: pytest.CaptureFixture[str], file: str
) -> None:
    project.configure(checked_by="cloud")
    project.write("rules/old.yaml", UNUSED_FILES[file])

    veto = await create(api_key="k")

    assert (await decide(veto))[0] == "allow"
    printed = "".join(capsys.readouterr())
    assert "veto/rules/old.yaml" in printed
    assert "Veto Cloud decides which calls run" in printed


@pytest.mark.parametrize("file", FILES_WITH_OUTPUT_RULES)
async def test_refuses_output_rules_it_cannot_use_also_when_veto_cloud_decides(project: Project, file: str) -> None:
    project.configure(checked_by="cloud")
    project.write("rules/old.yaml", FILES_WITH_OUTPUT_RULES[file])

    decision, reason = await decide(await create(api_key="k", log_level="silent"))

    assert decision == "deny"
    assert "veto/rules/old.yaml" in reason


@pytest.mark.parametrize("file", UNUSED_FILES)
@pytest.mark.parametrize("checked_by", ["local", "kernel", "custom", "api"])
async def test_refuses_an_unusable_rule_file_wherever_else_calls_are_checked(
    project: Project, checked_by: str, file: str
) -> None:
    project.configure(checked_by=checked_by)
    project.write("rules/old.yaml", UNUSED_FILES[file])

    decision, reason = await decide(await create(api_key="k", log_level="silent"))

    assert decision == "deny"
    assert "veto/rules/old.yaml" in reason
