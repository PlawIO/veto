"""Strict mode refuses every call while the rules can't be used, and says why."""

from __future__ import annotations

import os
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

import pytest
import yaml

from veto import ToolCallDeniedError, Veto, VetoOptions, protect
from veto.cli import main
from veto.core.protect import _reset_protect_cache_for_tests
from veto.integrations.pydanticai import wrap_pydanticai_tool
from veto.rules.policy_packs import get_built_in_policy_pack_names
from veto.types.config import NamedValidator, ValidationResult

RULE = """
  - id: block-large-transfers
    name: Block transfers over $1,000
    action: block
    tools: [transfer_funds]
    conditions:
      - field: arguments.amount
        operator: greater_than
        value: 1000
"""
VALID = f'version: "1.0"\nrules:{RULE}'
OTHER_TOOL = """version: "1.0"
rules:
  - id: block-deletes
    name: Block deletes
    action: block
    tools: [delete_file]
"""
LARGE_TRANSFER = {"amount": 12000, "memo": "aaaa"}
SMALL_TRANSFER = {"amount": 10, "memo": "bbbb"}


def with_condition(operator: str, value: str, field: str = "arguments.memo") -> str:
    return f"""version: "1.0"
rules:
  - id: block-large-transfers
    name: Block transfers over $1,000
    action: block
    tools: [transfer_funds]
    conditions:
      - field: {field}
        operator: {operator}
        value: {value}
"""


class TransferTool:
    name = "transfer_funds"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.handler = self._run_transfer

    async def _run_transfer(self, arguments: dict[str, Any]) -> str:
        self.calls.append(arguments)
        return "sent"


class Project:
    """A folder with a veto/ project in it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.veto = root / "veto"

    def config(self, content: str) -> None:
        self.veto.mkdir(exist_ok=True)
        (self.veto / "veto.config.yaml").write_text(content, encoding="utf-8")

    def rules(self, **files: str) -> None:
        for name, content in files.items():
            path = self.veto / "rules" / (name.replace("__", ".") + ("" if "__" in name else ".yaml"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

    def link(self, name: str, target: Path) -> None:
        (self.veto / "rules").mkdir(parents=True, exist_ok=True)
        (self.veto / "rules" / name).symlink_to(target)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    for name in ("VETO_API_KEY", "VETO_API_URL", "VETO_MODE", "VETO_LOG", "VETO_LOG_LEVEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    _reset_protect_cache_for_tests()
    return Project(tmp_path)


def local_config(mode: str = "strict", extra: str = "") -> str:
    return f'version: "1.0"\nmode: {mode}\nvalidation:\n  mode: local\n{extra}'


async def init(**options: Any) -> Veto:
    return await Veto.init(VetoOptions(**{"log_level": "silent", **options}))


async def assert_refuses(veto: Veto, says: list[str]) -> None:
    for tool_name in ("transfer_funds", "a_tool_no_rule_mentions"):
        result = await veto.guard(tool_name, SMALL_TRANSFER)
        assert result.decision == "deny"
        for phrase in says:
            assert phrase in (result.reason or "")

    tool = TransferTool()
    with pytest.raises(ToolCallDeniedError) as denied:
        await veto.wrap([tool])[0].handler(SMALL_TRANSFER)
    for phrase in says:
        assert phrase in str(denied.value)
    assert tool.calls == []

    output = veto.validate_output("transfer_funds", "sent")
    assert output.decision == "block"
    assert output.output is None
    assert says[0] in (output.reason or "")


async def assert_enforces(veto: Veto) -> None:
    tool = TransferTool()
    safe = veto.wrap([tool])[0]
    assert await safe.handler(SMALL_TRANSFER) == "sent"
    with pytest.raises(ToolCallDeniedError, match=r"Block transfers over \$1,000"):
        await safe.handler(LARGE_TRANSFER)
    assert tool.calls == [SMALL_TRANSFER]


FILE = "veto/rules/transfers.yaml"
RULE_ID = "block-large-transfers"

UNUSABLE_FILES: dict[str, tuple[str, list[str]]] = {
    "no version": (f"rules:{RULE}", ['"version" is missing', 'version: "1.0"']),
    "a version Veto does not know": (f'version: "2.0"\nrules:{RULE}', ['"2.0"', 'version: "1.0"']),
    "a version without quotes": (f"version: 1.0\nrules:{RULE}", ["quotes", 'version: "1.0"']),
    "broken YAML": ('version: "1.0"\nrules:\n  - id: a\n   name: "b\n', ["isn't valid YAML", "line "]),
    "an empty file": ("", ["empty", "rules: []"]),
    "every line commented out": ("# " + VALID.replace("\n", "\n# "), ["empty", "rules: []"]),
    "plain text": ("block transfers over 1000\n", ["list of rules"]),
    "a misspelled top-level field": (f'version: "1.0"\nrule:{RULE}', ['"rule"', '"rules"']),
    "nothing under rules": ('version: "1.0"\nrules:\n', ['"rules"', "rules: []"]),
    "rules twice": (f'{VALID}rules:{RULE.replace("transfer_funds", "delete_user")}', ['"rules"', "twice"]),
    "the same field twice in a rule": (
        VALID.replace("    action: block\n", "    action: block\n    action: allow\n"),
        ['"action"', "twice"],
    ),
    "a misspelled field in a rule": (VALID.replace("tools:", "tool:"), [RULE_ID, '"tool"', '"tools"']),
    "an action Veto does not know": (VALID.replace("action: block", "action: deny"), [RULE_ID, '"deny"', "block"]),
    "an operator Veto does not know": (VALID.replace("greater_than", "gt"), [RULE_ID, '"gt"', "greater_than"]),
    "a bare list with an unknown action": (
        f"- id: {RULE_ID}\n  name: Block\n  action: deny\n  tools: [transfer_funds]\n",
        [RULE_ID, '"deny"'],
    ),
    "a single rule with an unknown operator": (
        f"id: {RULE_ID}\nname: Block\naction: block\ntools: [transfer_funds]\n"
        "conditions:\n  - field: arguments.amount\n    operator: gt\n    value: 1000\n",
        [RULE_ID, '"gt"'],
    ),
    "a policy pack that does not exist": (
        'version: "1.0"\nextends: "@veto/finance"\n',
        ["@veto/finance", "@veto/financial"],
    ),
    "a pack plus a rule without its dash": (
        'version: "1.0"\nextends: "@veto/coding-agent"\nrules:\n'
        f"  id: {RULE_ID}\n  name: Block\n  action: block\n  tools: [transfer_funds]\n",
        ['"rules"', "list"],
    ),
    "a pattern Veto rejects as unsafe": (with_condition("matches", "'(a+)+$'"), [RULE_ID, "(a+)+$"]),
    "a pattern with a syntax error": (with_condition("matches", "'(aaa'"), [RULE_ID, "(aaa"]),
    "a limit with a comma": (with_condition("greater_than", '"1,000"', "arguments.amount"), [RULE_ID, "number", '"1,000"']),
    "a star in place of a tool name": (
        VALID.replace("tools: [transfer_funds]", 'tools: ["*"]'),
        [RULE_ID, '"tools[0]" is "*"', "leave tools out"],
    ),
    "a pattern in place of an agent name": (
        VALID.replace("tools: [transfer_funds]", 'tools: [transfer_funds]\n    agents: ["billing-*"]'),
        [RULE_ID, '"billing-*"', "leave agents out"],
    ),
    "text where in needs a list": (with_condition("in", "aaaa"), [RULE_ID, "list"]),
    "a misspelled time zone": (
        with_condition("within_hours", '{ start: "00:00", end: "00:00", timezone: "Europe/Istambul" }', "context.time"),
        [RULE_ID, "Europe/Istambul"],
    ),
    "an expression": (
        VALID.replace("field: arguments.amount\n        operator: greater_than\n        value: 1000", 'expression: "amount > 1000"'),
        [RULE_ID, "expression\" doesn't work in a rule file"],
    ),
    "a rate limit, which only TypeScript applies": (
        VALID + "    rate_limits:\n      - { scope: session, max_calls: 3, window_seconds: 60 }\n",
        [RULE_ID, "rate_limits", "TypeScript"],
    ),
    "a detector that only TypeScript has": (
        'version: "1.0"\nrules: []\noutput_rules:\n  - id: pii\n    name: Remove PII\n    action: redact\n'
        "    metadata: { detector: nvidia-gliner-pii }\n",
        ['output rule "pii"', "TypeScript"],
    ),
    "a budget": (
        VALID + "economic:\n  budgets:\n    - { scope: session, limit: 100, currency: USD, window: session }\n",
        ['"economic" does nothing in a rule file', "veto.config.yaml"],
    ),
    "session limits": (VALID + "sessionConstraints:\n  maxCalls: 1\n", ['"sessionConstraints" does nothing in a rule file']),
    "a default action of block": (
        VALID + "settings:\n  default_action: block\n",
        ['"settings.default_action" does nothing in a rule file', "operator: not_in"],
    ),
}

UNUSABLE_FOLDERS: dict[str, tuple[Callable[[Project], None], list[str]]] = {
    "one usable file and one broken file": (
        lambda project: project.rules(deletes=OTHER_TOOL, transfers=f"rules:{RULE}"),
        [FILE, '"version" is missing'],
    ),
    "no rules folder": (lambda project: None, ["veto/rules", "doesn't exist", "rules: []"]),
    "an empty rules folder": (
        lambda project: (project.veto / "rules").mkdir(parents=True),
        ["veto/rules", ".yaml", "rules: []"],
    ),
    "a rule file with another extension": (
        lambda project: project.rules(transfers__yaml__txt=VALID),
        ["veto/rules", "transfers.yaml.txt"],
    ),
    "a link to a rule file that is not there": (
        lambda project: (project.rules(transfers=VALID), project.link("shared.yaml", project.root / "gone.yaml")),
        ["veto/rules/shared.yaml", "link"],
    ),
    "a link to a rules folder that is not there": (
        lambda project: (project.rules(transfers=VALID), project.link("shared", project.root / "gone")),
        ["veto/rules/shared", "link"],
    ),
}

UNUSABLE: dict[str, tuple[Callable[[Project], None], list[str]]] = {
    **{
        title: ((lambda content: lambda project: project.rules(transfers=content))(content), [FILE, *says])
        for title, (content, says) in UNUSABLE_FILES.items()
    },
    **UNUSABLE_FOLDERS,
}


class TestRulesThatFailToLoad:
    @pytest.mark.parametrize("title", UNUSABLE)
    async def test_strict_refuses_every_call_and_says_why(self, title: str, project: Project) -> None:
        arrange, says = UNUSABLE[title]
        project.config(local_config())
        arrange(project)

        veto = await init()

        await assert_refuses(veto, says)
        assert veto.rules_load_error is not None

    @pytest.mark.parametrize("title", UNUSABLE)
    async def test_protect_refuses_too(self, title: str, project: Project) -> None:
        arrange, says = UNUSABLE[title]
        project.config(local_config())
        arrange(project)
        tool = TransferTool()

        safe = await protect(tool, log_level="silent")

        with pytest.raises(ToolCallDeniedError) as denied:
            await safe.handler(SMALL_TRANSFER)
        assert says[0] in str(denied.value)
        assert tool.calls == []

    @pytest.mark.parametrize("mode", ["log", "shadow"])
    @pytest.mark.parametrize("title", UNUSABLE)
    async def test_log_and_shadow_run_the_tool_and_record_the_refusal(
        self, title: str, mode: str, project: Project
    ) -> None:
        arrange, says = UNUSABLE[title]
        project.config(local_config(mode))
        arrange(project)
        veto = await init()
        tool = TransferTool()

        assert await veto.wrap([tool])[0].handler(LARGE_TRANSFER) == "sent"

        (record,) = yaml.safe_load(veto.export_decisions("json"))
        result = await veto.guard("a_tool_no_rule_mentions", LARGE_TRANSFER)
        assert result.decision == "allow"
        assert result.shadow_decision == ("deny" if mode == "shadow" else None)
        for phrase in says:
            assert phrase in record["reason"]
            assert phrase in (result.reason or "")

    @pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
    async def test_names_a_file_it_has_no_permission_to_read(self, project: Project) -> None:
        project.config(local_config())
        project.rules(transfers=VALID)
        (project.root / FILE).chmod(0)

        await assert_refuses(await init(), [FILE, "permission"])

    async def test_startup_log_lists_every_problem(
        self, project: Project, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project.config(local_config())
        project.rules(a=f"rules:{RULE}", b=with_condition("in", "aaaa"))

        veto = await init(log_level="error")

        printed = "".join(capsys.readouterr())
        assert "it will refuse every tool call until this is fixed" in printed
        assert "veto/rules/a.yaml" in printed
        assert "veto/rules/b.yaml" in printed
        assert "There is 1 more problem in the startup log." in (veto.rules_load_error or "")

    async def test_kernel_mode_needs_rules_and_cloud_mode_does_not(self, project: Project) -> None:
        project.config('validation:\n  mode: kernel\nkernel:\n  model: "m"\n')
        kernel = await init()
        assert "veto/rules doesn't exist" in ((await kernel.guard("transfer_funds", {})).reason or "")

        project.config("validation:\n  mode: cloud\n")
        assert (await init(api_key="k")).rules_load_error is None

    async def test_a_validator_cannot_let_a_call_through_first(self, project: Project) -> None:
        project.config(local_config())
        project.rules(transfers=f"rules:{RULE}")
        ask = NamedValidator(
            name="ask", priority=1, validate=lambda ctx: ValidationResult(decision="require_approval")
        )

        await assert_refuses(await init(validators=[ask]), [FILE])


@pytest.mark.parametrize("mode", ["log", "shadow"])
class TestARuleThatWorksNextToOneThatDoesNot:
    PATTERN_IN_TOOLS = OTHER_TOOL.replace('version: "1.0"\nrules:\n', "").replace("delete_file", '"delete_*"')

    @pytest.mark.parametrize("place", ["in two files", "in one file", "from code"])
    async def test_guard_still_goes_by_the_rule_that_works(self, place: str, mode: str, project: Project) -> None:
        if place == "from code":
            rules = [rule_in_code({}), {**rule_in_code({"action": "deny"}), "id": "refunds", "tools": ["refund"]}]
            veto = Veto.from_rules(rules=rules, mode=mode, log_level="silent")  # type: ignore[arg-type]
        else:
            project.config(local_config(mode))
            if place == "in one file":
                project.rules(transfers=VALID + self.PATTERN_IN_TOOLS)
            else:
                project.rules(transfers=VALID, deletes="rules: []\n")
            veto = await init()

        large = await veto.guard("transfer_funds", LARGE_TRANSFER)
        assert (large.decision, large.rule_id) == ("deny", RULE_ID)
        small = await veto.guard("transfer_funds", SMALL_TRANSFER)
        assert small.decision == "allow"
        assert "Veto couldn't load its rules" in (small.reason or "")

    @pytest.mark.parametrize("place", ["in one file", "from code"])
    async def test_outputs_are_still_redacted_and_blocked(self, place: str, mode: str, project: Project) -> None:
        def output_rule(name: str, action: str, operator: str, value: str) -> dict[str, Any]:
            conditions = [{"field": "output", "operator": operator, "value": value}]
            return {"id": name, "name": name, "action": action, "tools": ["read_file"], "output_conditions": conditions}

        output_rules = [
            output_rule("hide-keys", "redact", "matches", "KEY-[0-9]+"),
            output_rule("block-secrets", "block", "contains", "SECRET"),
            output_rule("unsafe", "redact", "matches", "(a+)+$"),
        ]
        if place == "from code":
            veto = Veto.from_rules(rules=[], output_rules=output_rules, mode=mode, log_level="silent")  # type: ignore[arg-type]
        else:
            project.config(local_config(mode))
            project.rules(outputs=yaml.safe_dump({"version": "1.0", "rules": [], "output_rules": output_rules}))
            veto = await init()

        assert veto.rules_load_error is not None
        assert veto.validate_output("read_file", "my KEY-42").output == "my [REDACTED]"
        assert veto.validate_output("read_file", "a SECRET").decision == "block"

    async def test_the_ready_made_helpers_let_calls_run(self, mode: str, project: Project) -> None:
        async def transfer_funds(amount: int, memo: str) -> str:
            return f"sent {amount}"

        project.config(local_config(mode))

        assert await wrap_pydanticai_tool(await init(), "transfer_funds", transfer_funds)(**LARGE_TRANSFER) == "sent 12000"


class TestRulesThatLoad:
    @pytest.mark.parametrize(
        "content",
        [
            VALID,
            VALID.replace('version: "1.0"\nrules:\n', ""),
            VALID.replace("value: 1000", "value: 1_000"),
            VALID.replace("value: 1000", "value: 1e3"),
            VALID.replace("value: 1000", 'value: "1000"'),
        ],
        ids=["a full file", "a bare list", "1_000", "1e3", "a limit in quotes"],
    )
    async def test_enforces_the_limit(self, content: str, project: Project) -> None:
        project.config(local_config())
        project.rules(transfers=content)

        await assert_enforces(await init())

    @pytest.mark.parametrize(
        ("field", "operator", "written", "value"),
        [
            ("country", "in", "[NO, SE]", "NO"),
            ("answer", "equals", "yes", "yes"),
            ("date", "equals", "2026-12-24", "2026-12-24"),
            ("time", "equals", "17:00", "17:00"),
        ],
    )
    async def test_reads_unquoted_values_as_text(
        self, field: str, operator: str, written: str, value: str, project: Project
    ) -> None:
        project.config(local_config())
        project.rules(transfers=with_condition(operator, written, f"arguments.{field}"))

        veto = await init()

        assert (await veto.guard("transfer_funds", {field: value})).decision == "deny"
        assert (await veto.guard("transfer_funds", {field: "other"})).decision == "allow"

    @pytest.mark.parametrize("window", ["{ start: 00:00, end: 00:00, timezone: UTC }", '"00:00-00:00"'])
    async def test_reads_time_windows(self, window: str, project: Project) -> None:
        project.config(local_config())
        project.rules(transfers=with_condition("within_hours", window, "context.time"))

        assert (await (await init()).guard("transfer_funds", {})).decision == "deny"

    @pytest.mark.parametrize("switch", ["false", "no", "off", "No"])
    async def test_a_rule_can_be_switched_off(self, switch: str, project: Project) -> None:
        project.config(local_config())
        project.rules(transfers=VALID.replace("    action:", f"    enabled: {switch}\n    action:"))

        veto = await init()

        assert veto.rules_load_error is None
        assert (await veto.guard("transfer_funds", LARGE_TRANSFER)).decision == "allow"

    async def test_an_empty_list_means_no_rules(
        self, project: Project, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project.config(local_config())
        project.rules(none='version: "1.0"\nrules: []\n')

        veto = await init(log_level="warn")

        assert (await veto.guard("transfer_funds", LARGE_TRANSFER)).decision == "allow"
        assert "no rule will stop a tool call" in "".join(capsys.readouterr())

    @pytest.mark.parametrize("name", ["transfers.yaml.txt", "transfers.json"])
    async def test_names_the_files_it_ignores(
        self, name: str, project: Project, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project.config(local_config())
        project.rules(**{name.replace(".", "__"): VALID, "deletes": OTHER_TOOL})

        veto = await init(log_level="warn")

        assert (await veto.guard("delete_file", {})).decision == "deny"
        assert f"so it ignores {name}" in "".join(capsys.readouterr())

    async def test_reads_rules_behind_a_linked_folder(self, project: Project) -> None:
        shared = project.root / "shared"
        shared.mkdir()
        (shared / "transfers.yaml").write_text(VALID, encoding="utf-8")
        project.config(local_config())
        project.link("shared", shared)
        project.link("loop", project.veto)

        await assert_enforces(await init())

    async def test_ignores_files_an_editor_leaves_behind(self, project: Project) -> None:
        project.config(local_config())
        project.rules(transfers=VALID)
        project.link(".#transfers.yaml", Path("yaz@laptop.1234"))
        (project.veto / "rules" / "._transfers.yaml").write_bytes(b"\x00\x05\x16\x07")

        await assert_enforces(await init())

    @pytest.mark.parametrize("pack", get_built_in_policy_pack_names())
    async def test_every_built_in_pack_loads(self, pack: str, project: Project) -> None:
        project.config(local_config())
        project.rules(pack=f'version: "1.0"\nextends: "{pack}"\nrules:\n  # your own rules\n')

        assert (await init()).rules_load_error is None

    @pytest.mark.parametrize("arguments", [["init"], ["init", "--pack", "@veto/financial"], ["init", "--mode", "log"]])
    async def test_a_project_from_veto_init_loads(self, arguments: list[str], project: Project) -> None:
        assert main([*arguments, "--agent", "none", "--json"]) == 0

        assert (await init()).rules_load_error is None


UNUSABLE_IN_CODE: dict[str, tuple[Any, list[str]]] = {
    "an action Veto does not know": ({"action": "deny"}, ['"action"', '"deny"']),
    "an action without a value": ({"action": None}, ['"action"', "missing"]),
    "an operator Veto does not know": ({"operator": "gt"}, ['"gt"', "greater_than"]),
    "a limit with a comma": ({"value": "1,000"}, ["number", '"1,000"']),
    "a misspelled operator field": ({"op": "greater_than", "operator": ...}, ['operator" is missing']),
    "text where in needs a list": ({"operator": "in", "value": "US"}, ["list"]),
    "an unsafe pattern": ({"operator": "matches", "value": "(a+)+$"}, ["(a+)+$"]),
    "an expression": ({"expression": "amount > 1000"}, ["expression", "TypeScript"]),
    "tools that are not a list": ({"tools": "transfer_funds"}, ['"tools"', "list"]),
}


def rule_in_code(changes: dict[str, Any]) -> dict[str, Any]:
    condition: dict[str, Any] = {"field": "arguments.amount", "operator": "greater_than", "value": 1000}
    rule: dict[str, Any] = {
        "id": RULE_ID,
        "name": "Block transfers over $1,000",
        "action": "block",
        "tools": ["transfer_funds"],
        "conditions": [condition],
    }
    for name, value in changes.items():
        owner = rule if name in rule else condition
        if value is ...:
            del owner[name]
        else:
            owner[name] = value
    return rule


class TestRulesFromCode:
    @pytest.mark.parametrize("title", UNUSABLE_IN_CODE)
    async def test_strict_refuses_every_call_and_says_why(self, title: str, project: Project) -> None:
        changes, says = UNUSABLE_IN_CODE[title]
        rules = [rule_in_code(changes)]

        for veto in (
            Veto.from_rules(rules=rules, log_level="silent"),
            Veto.local(rules=rules, log_level="silent"),
            Veto.local(bundle={"rules": rules}, log_level="silent"),
        ):
            await assert_refuses(veto, [RULE_ID, *says])

        tool = TransferTool()
        safe = await protect(tool, rules=rules, log_level="silent")
        with pytest.raises(ToolCallDeniedError, match=RULE_ID):
            await safe.handler(SMALL_TRANSFER)

    @pytest.mark.parametrize(
        "changes",
        [
            {},
            {"action": ...},
            {"value": Decimal("1000")},
            {"value": "1000"},
            {"tools": ("transfer_funds",)},
            {"tools": {"transfer_funds"}},
        ],
        ids=["as written", "no action means block", "a Decimal", "a limit in quotes", "a tuple", "a set"],
    )
    async def test_enforces_rules_written_in_python(self, changes: dict[str, Any], project: Project) -> None:
        rules = [rule_in_code(changes)]

        await assert_enforces(Veto.from_rules(rules=rules, log_level="silent"))
        await assert_enforces(Veto.from_rules(rules=tuple(rules), log_level="silent"))  # type: ignore[arg-type]

    async def test_a_set_works_where_a_rule_needs_a_list(self, project: Project) -> None:
        rule = rule_in_code({"operator": "in", "value": {5, 6}})
        veto = Veto.from_rules(rules=[rule], log_level="silent")

        assert (await veto.guard("transfer_funds", {"amount": 5})).decision == "deny"
        assert (await veto.guard("transfer_funds", {"amount": 7})).decision == "allow"

    async def test_a_rule_that_is_not_a_dict_is_not_skipped(self, project: Project) -> None:
        for rules in (["block transfers"], "block transfers", 5):
            veto = Veto.from_rules(rules=rules, log_level="silent")  # type: ignore[arg-type]
            await assert_refuses(veto, ["must be a"])

    async def test_a_server_may_understand_what_this_engine_does_not(self, project: Project) -> None:
        rule = rule_in_code({"expression": "amount > 1000"})

        veto = Veto.from_rules(rules=[rule], validation_mode="cloud", api_key="k", log_level="silent")

        assert veto.rules_load_error is None


class TestNothingSetUp:
    @pytest.mark.parametrize("options", [{}, {"bundle": {}}], ids=str)
    async def test_local_without_rules_refuses(self, options: dict[str, Any], project: Project) -> None:
        await assert_refuses(Veto.local(log_level="silent", **options), ['"rules" is missing', "empty list"])

    @pytest.mark.parametrize("options", [{"rules": []}, {"bundle": {"rules": []}}, {"output_rules": []}], ids=str)
    async def test_local_with_an_empty_list_allows(self, options: dict[str, Any], project: Project) -> None:
        veto = Veto.local(log_level="silent", **options)

        assert (await veto.guard("transfer_funds", LARGE_TRANSFER)).decision == "allow"

    @pytest.mark.parametrize("api_key", [None, "", "  "])
    @pytest.mark.parametrize("has_rules", [True, False])
    async def test_protect_refuses_when_the_api_key_is_empty(
        self, has_rules: bool, api_key: Optional[str], project: Project
    ) -> None:
        if has_rules:
            project.config(local_config())
            project.rules(transfers=VALID)
        tool = TransferTool()

        safe = await protect(tool, api_key=api_key, log_level="silent")

        with pytest.raises(ToolCallDeniedError, match="api_key was passed, but it's empty"):
            await safe.handler(SMALL_TRANSFER)
        assert tool.calls == []

    async def test_an_empty_key_does_not_matter_next_to_rules(self, project: Project) -> None:
        tool = TransferTool()

        safe = await protect(tool, api_key=None, rules=[rule_in_code({})], log_level="silent")

        assert await safe.handler(SMALL_TRANSFER) == "sent"
        with pytest.raises(ToolCallDeniedError):
            await safe.handler(LARGE_TRANSFER)

    async def test_init_with_an_empty_key(self, project: Project, capsys: pytest.CaptureFixture[str]) -> None:
        await assert_refuses(await init(api_key=""), ["api_key was passed, but it's empty"])

        project.config(local_config())
        project.rules(transfers=VALID)
        await assert_enforces(await init(api_key="", log_level="warn"))
        assert "api_key was passed, but it's empty" in "".join(capsys.readouterr())

    @pytest.mark.parametrize("entry", ["veto.config.yaml", "rules"])
    async def test_protect_does_not_fall_back_to_a_pack_in_a_veto_project(
        self, entry: str, project: Project
    ) -> None:
        if entry == "rules":
            (project.veto / "rules").mkdir(parents=True)
        else:
            project.veto.mkdir()
            (project.veto / entry).symlink_to(project.root / "gone.yaml")
        tool = TransferTool()

        safe = await protect(tool, log_level="silent")

        with pytest.raises(ToolCallDeniedError):
            await safe.handler(SMALL_TRANSFER)
        assert tool.calls == []

    async def test_safe_fallback_still_allows_everything_loudly(
        self, project: Project, capsys: pytest.CaptureFixture[str]
    ) -> None:
        project.config(local_config())
        project.rules(transfers=f"rules:{RULE}")
        tool = TransferTool()

        safe = await protect(tool, safe_fallback=True, log_level="silent")

        assert await safe.handler(LARGE_TRANSFER) == "sent"
        printed = capsys.readouterr().err
        assert "ALLOW-ALL" in printed
        assert FILE in printed


def test_validate_policy_agrees_with_the_loader(
    project: Project, capsys: pytest.CaptureFixture[str]
) -> None:
    project.rules(transfers=with_condition("greater_than", '"1,000"', "arguments.amount"))
    assert main(["validate-policy", FILE, "--json"]) == 1
    assert RULE_ID in capsys.readouterr().out

    project.rules(transfers=VALID)
    assert main(["validate-policy", FILE, "--json"]) == 0
