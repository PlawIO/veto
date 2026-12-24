"""
Policy unit testing framework.

Reads YAML fixture files and evaluates each test case against rules
loaded from policy YAML files (no LLM, no network).
"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import yaml

from veto.rules.condition_evaluator import evaluate_condition_collections
from veto.rules.rule_files import (
    LoadedRuleFiles,
    RuleFile,
    find_config_problems,
    load_rule_files,
    locate_rules,
    read_config_file,
    read_rule_file,
)
from veto.testing.types import (
    TestExpect,
    VetoTestCase,
    VetoTestResult,
    VetoTestRunResult,
    VetoTestSuite,
)
from veto.utils.logger import create_logger


def normalize_expected_decision(expected: str) -> str:
    """Normalize fixture expectations to match engine output.

    block/deny -> deny, warn/log -> allow (non-blocking).
    """
    if expected in ("block", "deny"):
        return "deny"
    if expected in ("warn", "log"):
        return "allow"
    return expected


def load_suites(fixtures_path: str) -> tuple[list[VetoTestSuite], list[str]]:
    """Load test suites from YAML files."""
    suites: list[VetoTestSuite] = []
    errors: list[str] = []
    path = Path(fixtures_path).resolve()

    if not path.exists():
        errors.append(f"Fixture path not found: {path}")
        return suites, errors

    files: list[Path] = []
    if path.is_file():
        files = [path]
    else:
        files = sorted(path.rglob("*.yaml")) + sorted(path.rglob("*.yml"))
        if not files:
            errors.append(f"No YAML fixture files found in: {path}")

    for f in files:
        try:
            content = f.read_text()
            parsed = yaml.safe_load(content)
        except Exception as e:
            errors.append(f"Error loading {f}: {e}")
            continue

        if not isinstance(parsed, dict) or "suite" not in parsed or "tests" not in parsed:
            errors.append(f"Invalid fixture format in {f}")
            continue

        test_cases: list[VetoTestCase] = []
        for tc in parsed["tests"]:
            expect_data = tc.get("expect", {})
            test_cases.append(
                VetoTestCase(
                    id=tc["id"],
                    tool=tc["tool"],
                    arguments=tc.get("arguments", {}),
                    expect=TestExpect(
                        decision=expect_data.get("decision", "allow"),
                        rule_id=expect_data.get("rule_id"),
                    ),
                    description=tc.get("description"),
                    context=tc.get("context"),
                )
            )
        suites.append(VetoTestSuite(suite=parsed["suite"], tests=test_cases))

    return suites, errors


def load_rules(policy_path: str) -> List[Dict[str, Any]]:
    """Load rules from policy YAML files. Raises when a file can't be used.

    A test against the rules that are left would pass or fail for the wrong reason.
    """
    path = Path(policy_path).resolve()
    logger = create_logger("warn")
    loaded: Union[RuleFile, LoadedRuleFiles]
    problems: List[str] = []
    if path.is_file():
        loaded = read_rule_file(path, logger)
    else:
        config_path = path / "veto.config.yaml"
        config = read_config_file(config_path) or {}
        rules_dir, recursive = locate_rules(path, config)
        if rules_dir == path / "rules" and not rules_dir.is_dir():
            rules_dir = path
        loaded = load_rule_files(rules_dir, recursive, logger)
        problems = [*find_config_problems(config, config_path), *loaded.input_problems]
        if loaded.no_rule_files is not None:
            problems.append(loaded.no_rule_files)

    problems.extend([*loaded.problems, *loaded.local_problems])
    if problems:
        raise ValueError("\n".join(problems))
    return loaded.rules


def evaluate_test_case(
    rules: List[Dict[str, Any]], test_case: VetoTestCase
) -> Tuple[str, Optional[str]]:
    """Evaluate a test case against rules. Returns (decision, rule_id)."""
    for rule in rules:
        if not rule.get("enabled", True):
            continue

        rule_tools = rule.get("tools", [])
        if rule_tools and test_case.tool not in rule_tools:
            continue

        if not _matches_conditions(rule, test_case):
            continue

        action = rule.get("action", "allow")
        rule_id = rule.get("id")

        if action in ("block", "deny"):
            return "deny", rule_id
        elif action == "allow":
            return "allow", rule_id
        elif action in ("warn", "log"):
            return "allow", rule_id
        elif action == "require_approval":
            return "require_approval", rule_id

    return "allow", None


def _matches_conditions(rule: Dict[str, Any], test_case: VetoTestCase) -> bool:
    """Compare the way the engine does, so a passing test means the rule works."""
    context = test_case.context or {}

    def with_fixture_context(condition: Dict[str, Any]) -> Dict[str, Any]:
        root, _, name = str(condition.get("field", "")).partition(".")
        if root != "context" or name.partition(".")[0] not in context:
            return condition
        return {**condition, "field": f"fixture.{name}"}

    groups = rule.get("condition_groups")
    return evaluate_condition_collections(
        conditions=[with_fixture_context(item) for item in rule.get("conditions") or []],
        condition_groups=[[with_fixture_context(item) for item in group] for group in groups]
        if groups
        else None,
        context={
            **context,
            **test_case.arguments,
            "arguments": test_case.arguments,
            "tool_name": test_case.tool,
            "fixture": context,
        },
        unreadable_number_matches=rule.get("action") != "allow",
    )


def run_tests(
    fixtures_path: str = "./veto/tests",
    policy_path: str = "./veto",
    coverage: bool = False,
    quiet: bool = False,
) -> VetoTestRunResult:
    """Run policy unit tests from YAML fixtures."""
    suites, load_errors = load_suites(fixtures_path)

    if load_errors and not quiet:
        for err in load_errors:
            print(f"  Error: {err}")

    rules = load_rules(policy_path)
    results: list[VetoTestResult] = []

    for suite in suites:
        if not quiet:
            print(f"\n{suite.suite}")

        for tc in suite.tests:
            actual_decision, actual_rule_id = evaluate_test_case(rules, tc)
            normalized = normalize_expected_decision(tc.expect.decision)

            decision_match = actual_decision == normalized
            rule_id_match = tc.expect.rule_id is None or actual_rule_id == tc.expect.rule_id
            passed = decision_match and rule_id_match

            error = None
            if not decision_match:
                error = f"expected decision '{tc.expect.decision}' but got '{actual_decision}'"
            elif not rule_id_match:
                error = f"expected rule_id '{tc.expect.rule_id}' but got '{actual_rule_id}'"

            result = VetoTestResult(
                test_id=tc.id,
                suite=suite.suite,
                passed=passed,
                expected=tc.expect,
                actual_decision=actual_decision,
                actual_rule_id=actual_rule_id,
                error=error,
            )
            results.append(result)

            if not quiet:
                badge = "  PASS" if passed else "  FAIL"
                desc = f" -- {tc.description}" if tc.description else ""
                print(f"{badge} {tc.id}{desc}")
                if error:
                    print(f"       {error}")

    total_passed: int = sum(1 for r in results if r.passed)
    failed = len(results) - total_passed

    if not quiet:
        print(f"\nTests: {total_passed} passed" + (f", {failed} failed" if failed else ""))

    if coverage and not quiet:
        _print_coverage(rules, results)

    return VetoTestRunResult(total=len(results), passed=total_passed, failed=failed, results=results)


def _print_coverage(rules: List[Dict[str, Any]], results: List[VetoTestResult]) -> None:
    tested_ids = {r.expected.rule_id for r in results if r.expected.rule_id}
    all_ids = [r.get("id") for r in rules if r.get("id")]
    untested = [rid for rid in all_ids if rid not in tested_ids]

    print("\nCoverage:")
    print(f"  Rules with tests:    {len(tested_ids)}")
    print(f"  Rules without tests: {len(untested)}")

    if untested:
        print("\n  Untested rule IDs:")
        for rid in untested:
            print(f"    {rid}")
