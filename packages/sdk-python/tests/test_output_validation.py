"""
Tests for output validation and redaction.
"""

from __future__ import annotations

from collections import defaultdict, namedtuple
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel, ConfigDict, Field, RootModel, computed_field, field_serializer, model_serializer

from veto import Veto, VetoOptions
from veto.cloud.client import VetoCloudClient
from veto.cloud.policy_cache import PolicyCache
from veto.cloud.types import ValidationResponse
from veto.core.output_validator import OutputValidator, OutputValidatorOptions


def _write_config(veto_dir: Path) -> None:
    (veto_dir / "rules").mkdir(parents=True, exist_ok=True)
    (veto_dir / "veto.config.yaml").write_text(
        """
version: "1.0"
mode: "strict"
validation:
  mode: "cloud"
logging:
  level: "silent"
rules:
  directory: "./rules"
  recursive: true
""",
        encoding="utf-8",
    )


def _mock_cloud_client() -> MagicMock:
    client = MagicMock(spec=VetoCloudClient)
    client._base_url = "https://api.veto.so"
    client._api_key = "test-key"
    client.register_tools = AsyncMock(return_value=MagicMock(success=True, registered_tools=[]))
    client.validate = AsyncMock(
        return_value=ValidationResponse(decision="allow", reason="allowed")
    )
    client.fetch_policy = AsyncMock(return_value=None)
    return client


async def _init_veto(veto_dir: Path, policy: str) -> Veto:
    _write_config(veto_dir)
    (veto_dir / "rules" / "policy.yaml").write_text(policy, encoding="utf-8")

    veto = await Veto.init(
        VetoOptions(
            api_key="test-key",
            log_level="silent",
            config_dir=str(veto_dir),
        )
    )

    mock_client = _mock_cloud_client()
    veto._cloud_client = mock_client
    veto._policy_cache = PolicyCache(mock_client)
    return veto


class TestOutputValidation:
    async def test_standalone_redaction(self, tmp_path: Path) -> None:
        veto = await _init_veto(
            tmp_path / "veto",
            """
version: "1.0"
rules: []
output_rules:
  - id: redact-email
    name: Redact email
    enabled: true
    action: redact
    tools: [profile_tool]
    output_conditions:
      - field: output.user.contact.email
        operator: matches
        value: "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\\\.[A-Za-z]{2,}"
    redact_with: "[EMAIL]"
""",
        )

        result = veto.validate_output(
            "profile_tool",
            {
                "user": {
                    "contact": {
                        "email": "alice@example.com",
                    }
                }
            },
        )

        assert result.decision == "allow"
        assert result.redactions == 1
        assert result.output["user"]["contact"]["email"] == "[EMAIL]"

    async def test_standalone_block(self, tmp_path: Path) -> None:
        veto = await _init_veto(
            tmp_path / "veto",
            """
version: "1.0"
rules: []
output_rules:
  - id: block-secret
    name: Block secret output
    enabled: true
    action: block
    tools: [report_tool]
    description: Secret output blocked
    output_conditions:
      - field: output.message
        operator: contains
        value: SECRET
""",
        )

        result = veto.validate_output(
            "report_tool",
            {"message": "contains SECRET data"},
        )

        assert result.decision == "block"
        assert result.reason == "Secret output blocked"

    async def test_block_precedence_over_redact(self, tmp_path: Path) -> None:
        veto = await _init_veto(
            tmp_path / "veto",
            """
version: "1.0"
rules: []
output_rules:
  - id: redact-card
    name: Redact card
    enabled: true
    action: redact
    tools: [billing_tool]
    output_conditions:
      - field: output.card
        operator: matches
        value: "\\\\d{16}"
    redact_with: "[CARD]"
  - id: block-card
    name: Block card
    enabled: true
    action: block
    tools: [billing_tool]
    output_conditions:
      - field: output.card
        operator: matches
        value: "\\\\d{16}"
""",
        )

        result = veto.validate_output(
            "billing_tool",
            {"card": "4242424242424242"},
        )

        assert result.decision == "block"
        assert result.redactions == 0

    async def test_unsafe_regex_rejected(self, tmp_path: Path) -> None:
        veto = await _init_veto(
            tmp_path / "veto",
            """
version: "1.0"
rules: []
output_rules:
  - id: unsafe-block
    name: Unsafe block
    enabled: true
    action: block
    tools: [unsafe_tool]
    output_conditions:
      - field: output.value
        operator: matches
        value: "(a+)+"
""",
        )

        result = veto.validate_output(
            "unsafe_tool",
            {"value": "aaaaaaaa"},
        )

        assert result.decision == "block"
        assert "unsafe-block" in (result.reason or "")

    async def test_tool_filtering(self, tmp_path: Path) -> None:
        veto = await _init_veto(
            tmp_path / "veto",
            """
version: "1.0"
rules: []
output_rules:
  - id: tool-specific-redact
    name: Tool specific redact
    enabled: true
    action: redact
    tools: [tool_a]
    output_conditions:
      - field: output.email
        operator: matches
        value: "[^@]+@[^@]+"
    redact_with: "[MASKED]"
""",
        )

        result = veto.validate_output(
            "tool_b",
            {"email": "alice@example.com"},
        )

        assert result.decision == "allow"
        assert result.output["email"] == "alice@example.com"
        assert result.matched_rule_ids == []

    async def test_wrap_redacts_output(self, tmp_path: Path) -> None:
        veto = await _init_veto(
            tmp_path / "veto",
            """
version: "1.0"
rules: []
output_rules:
  - id: wrap-redact
    name: Wrap redaction
    enabled: true
    action: redact
    tools: [get_profile]
    output_conditions:
      - field: output.email
        operator: matches
        value: "[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\\\.[A-Za-z]{2,}"
    redact_with: "[EMAIL]"
""",
        )

        class MockTool:
            name = "get_profile"
            description = "profile tool"

            async def handler(self, args):  # type: ignore[no-untyped-def]
                _ = args
                return {"email": "alice@example.com"}

        wrapped = veto.wrap([MockTool()])
        result = await wrapped[0].handler({})
        assert result["email"] == "[EMAIL]"

    async def test_wrap_blocks_output(self, tmp_path: Path) -> None:
        veto = await _init_veto(
            tmp_path / "veto",
            """
version: "1.0"
rules: []
output_rules:
  - id: wrap-block
    name: Wrap block
    enabled: true
    action: block
    tools: [get_secret]
    description: Output blocked by policy
    output_conditions:
      - field: output.secret
        operator: contains
        value: token
""",
        )

        class MockTool:
            name = "get_secret"
            description = "secret tool"

            async def handler(self, args):  # type: ignore[no-untyped-def]
                _ = args
                return {"secret": "api-token-123"}

        wrapped = veto.wrap([MockTool()])
        with pytest.raises(RuntimeError, match="Output blocked by policy"):
            await wrapped[0].handler({})


@dataclass(frozen=True)
class Contact:
    email: str


class Customer(BaseModel):
    name: str
    contact: Contact


class Greeting(BaseModel):
    user: str

    @computed_field
    @property
    def address(self) -> str:
        return f"{self.user}@example.com"


class Account(BaseModel):
    bank: str
    number: str

    @computed_field
    @property
    def account(self) -> str:
        return self.bank + self.number


class Reading(BaseModel):
    email: str

    @computed_field
    @property
    def score(self) -> float:
        return float("nan")


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str


class Branch(BaseModel):
    email: str
    children: list["Branch"] = []


class Team(Greeting):
    members: list["Team"] = []


class Member(BaseModel):
    name: str
    email: str = Field(exclude=True)
    password: str = Field(default="", exclude=True, repr=False)


class Masked(BaseModel):
    email: str
    level: int = 0

    @field_serializer("email")
    def mask(self, value: str) -> str:
        return f"{value[0]}***"

    @field_serializer("level")
    def name_level(self, value: int) -> str:
        return ["guest", "admin"][value]


class LeftOut(BaseModel):
    risk: int = Field(exclude=True)
    level: str = Field(exclude=True)
    tags: list[str] = Field(exclude=True)
    limit: int = 100


class Emptied(BaseModel):
    risk: int
    level: str
    tags: list[str]
    limit: int = 100

    @field_serializer("risk", "level", "tags")
    def empty(self, _: Any) -> None:
        return None


class Price:
    def __init__(self, amount: int) -> None:
        self.amount = amount

    def __str__(self) -> str:
        return f"{self.amount} EUR"


class Invoice(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    total: Price

    @field_serializer("total")
    def show_amount(self, value: Price) -> int:
        return value.amount


class Reply(BaseModel):
    user: str

    @model_serializer
    def wrap(self) -> dict[str, Any]:
        return {"ok": True, "user": self.user}


class Signature(BaseModel):
    user: str

    @model_serializer
    def sign(self) -> str:
        return f"{self.user}@example.com"


class Whole(RootModel[Any]):
    pass


class Note:
    def __str__(self) -> str:
        return "written by ann@example.com"


class Closed:
    def __str__(self) -> str:
        raise OSError("connection closed for ann@example.com")


@dataclass(frozen=True)
class Address:
    line1: str


Row = namedtuple("Row", ["id", "email"])

EMAIL = r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}"


async def _with_rule(folder: Path, action: str, operator: str, value: str, field: str = "output", mode: str = "strict") -> Veto:
    (folder / "rules").mkdir(parents=True)
    (folder / "veto.config.yaml").write_text(
        f'version: "1.0"\nmode: {mode}\nvalidation:\n  mode: local\nlogging:\n  level: silent\n',
        encoding="utf-8",
    )
    (folder / "rules" / "results.yaml").write_text(
        f"""
version: "1.0"
rules: []
output_rules:
  - id: a-rule
    name: A rule for results
    action: {action}
    output_conditions:
      - field: {field}
        operator: {operator}
        value: '{value}'
    redact_with: "[hidden]"
""",
        encoding="utf-8",
    )
    return await Veto.init(VetoOptions(config_dir=str(folder)))


def _decide(result: Any, field: str, operator: str, value: Any, **more: Any) -> str:
    condition = {"field": field, "operator": operator, "value": value, **more}
    rule = {"id": "a-rule", "name": "A rule for results", "action": "block", "output_conditions": [condition]}
    validator = OutputValidator(OutputValidatorOptions(logger=MagicMock(), get_rules_for_tool=lambda _: [rule]))
    return validator.validate("any_tool", result).decision


class TestStructuredResults:
    @pytest.mark.parametrize(
        ("result", "expected"),
        [
            ({"contact": {"email": "ann@example.com"}}, {"contact": {"email": "[hidden]"}}),
            ([{"email": "ann@example.com"}, {"email": None}], [{"email": "[hidden]"}, {"email": None}]),
            (["Ann <ann@example.com>", 7], ["Ann <[hidden]>", 7]),
            (("ann@example.com", {"id": 1}), ("[hidden]", {"id": 1})),
            (Row(1, "ann@example.com"), Row(1, "[hidden]")),
            ({"ann@example.com"}, {"[hidden]"}),
            (Contact("ann@example.com"), Contact("[hidden]")),
            (Customer(name="Ann", contact=Contact("ann@example.com")), Customer(name="Ann", contact=Contact("[hidden]"))),
            ([Note()], ["written by [hidden]"]),
        ],
    )
    async def test_redacts_inside_and_keeps_the_type(self, tmp_path: Path, result: Any, expected: Any) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        before = repr(result)

        checked = veto.validate_output("any_tool", result)

        assert checked.decision == "allow"
        assert checked.output == expected
        assert type(checked.output) is type(expected)
        assert checked.redactions == 1
        assert repr(result) == before

    async def test_returns_the_same_object_when_nothing_matches(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        result = {"contact": Contact("none"), "rows": [1, 2.5, None, True]}

        assert veto.validate_output("any_tool", result).output is result

    async def test_redacts_a_result_that_holds_itself(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        result: dict[str, Any] = {"email": "ann@example.com", "child": {}}
        result["child"]["parent"] = result

        checked = veto.validate_output("any_tool", result)

        assert checked.output["email"] == "[hidden]"
        assert checked.output["child"]["parent"] is checked.output

    async def test_reads_records_that_point_at_each_other_once(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        people = [{"email": "ann@example.com"} for _ in range(40)]
        for person in people:
            person["friends"] = [other for other in people if other is not person]  # type: ignore[assignment]

        checked = veto.validate_output("any_tool", people)

        assert checked.redactions == 40
        assert all(person["email"] == "[hidden]" for person in checked.output)
        assert checked.output[0]["friends"][0] is checked.output[1]

    @pytest.mark.parametrize(
        ("operator", "result"),
        [
            ("contains", {"file": "TOP SECRET plan"}),
            ("contains", ["TOP SECRET plan"]),
            ("contains", [{"file": {"text": "TOP SECRET plan"}}]),
            ("matches", {"file": "TOP SECRET plan"}),
            ("matches", [Contact("TOP SECRET plan")]),
        ],
    )
    async def test_blocks_text_inside(self, tmp_path: Path, operator: str, result: Any) -> None:
        veto = await _with_rule(tmp_path, "block", operator, "top secret")

        assert veto.validate_output("any_tool", result).decision == "block"

    async def test_not_contains_looks_inside(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "block", "not_contains", "approved")

        assert veto.validate_output("any_tool", {"state": "Approved by Bo"}).decision == "allow"
        assert veto.validate_output("any_tool", {"state": "draft"}).decision == "block"
        assert veto.validate_output("any_tool", ["approved"]).decision == "allow"
        assert veto.validate_output("any_tool", ["not approved"]).decision == "block"

    @pytest.mark.parametrize("result", [{"id": 7}, {"state": None}, {"state": 7}, "draft", None])
    def test_not_contains_holds_for_a_field_without_text(self, result: Any) -> None:
        assert _decide(result, "output.state", "not_contains", "approved") == "block"

    async def test_redacts_in_any_case(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)

        assert veto.validate_output("any_tool", "Write to ANN@Example.COM").output == "Write to [hidden]"

    async def test_a_field_name_counts_as_the_label(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"\b(mrn|dob)\b\s*:?\s*[\d-]{4,}")
        result = {"mrn": "00123456", "dob": date(1980, 2, 3), "old": {"MRN": [123456]}, "note": "mrn unknown", "id": 7001}

        checked = veto.validate_output("any_tool", result)

        assert checked.output == {
            "mrn": "[hidden]",
            "dob": "[hidden]",
            "old": {"MRN": ["[hidden]"]},
            "note": "mrn unknown",
            "id": 7001,
        }

    @pytest.mark.parametrize("operator", ["contains", "matches"])
    async def test_a_field_name_that_is_one_word_is_not_text(self, tmp_path: Path, operator: str) -> None:
        veto = await _with_rule(tmp_path, "block", operator, "password")

        assert veto.validate_output("any_tool", {"password_changed": "yesterday"}).decision == "allow"

    @pytest.mark.parametrize(("operator", "value"), [("contains", "AKIA"), ("matches", r"\bAKIA[0-9A-Z]{16}\b")])
    def test_a_name_with_a_digit_such_as_a_key_is_text(self, operator: str, value: str) -> None:
        assert _decide({"users": {"AKIAIOSFODNN7EXAMPLE": "ann"}}, "output", operator, value) == "block"

    def test_a_name_with_a_digit_that_a_class_gives_is_not_text(self) -> None:
        assert _decide(Loose(name="Ann", line1="Main St"), "output", "contains", "line1") == "block"
        assert _decide(Address(line1="Main St"), "output", "contains", "line1") == "allow"

    async def test_hides_what_a_redact_rule_finds_in_a_name_of_one_word(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"bluebird|\d{10}")
        result = {"4155550123": "delivered", "bluebird_budget": 5, "plan": {"bluebird": None}}

        checked = veto.validate_output("any_tool", result)

        assert checked.output == {"[hidden]": "delivered", "[hidden]_budget": 5, "plan": {"[hidden]": None}}
        assert checked.redactions == 3

    async def test_leaves_the_names_that_a_class_gives_its_fields(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", "contact|number|account")
        customer = Customer(name="Ann", contact=Contact("none"))
        account = Account(bank="1", number="2")

        assert veto.validate_output("any_tool", [customer, account]).output == [customer, account]
        assert veto.validate_output("any_tool", [customer, "contact"]).output == [customer, "[hidden]"]
        assert veto.validate_output("any_tool", Loose(name="Ann", contact_1=1)).output.model_dump() == {
            "name": "Ann",
            "[hidden]_1": 1,
        }

    async def test_reads_both_values_when_two_names_look_the_same(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)

        checked = veto.validate_output("any_tool", {1: "ann@example.com", "1": "none"})

        assert checked.output == {1: "[hidden]", "1": "none"}

    async def test_redacts_an_email_address_used_as_a_name(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        result = {"total": 3, "ann@example.com": {"plan": "pro"}, "bo@example.com": 2, ("ann@example.com", 1): "x"}

        checked = veto.validate_output("any_tool", result)

        assert list(checked.output.items()) == [
            ("total", 3),
            ("[hidden]", {"plan": "pro"}),
            ("[hidden] 2", 2),
            ("['[hidden]', 1]", "x"),
        ]
        assert checked.redactions == 3

    async def test_keeps_every_value_when_a_hidden_name_is_already_taken(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        result = {"ann@example.com": 1, "[hidden]": 2, "[hidden] 2": 3, "bo@example.com": 4}

        assert veto.validate_output("any_tool", result).output == {
            "[hidden] 3": 1,
            "[hidden]": 2,
            "[hidden] 2": 3,
            "[hidden] 4": 4,
        }

    async def test_hides_a_value_found_by_a_name_that_is_hidden_too(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"[\w.]+@[\w.]+(: \d+)?")

        checked = veto.validate_output("any_tool", {"ann@example.com": [4155550123], "id": 4155550123})

        assert checked.output == {"[hidden]": ["[hidden]"], "id": 4155550123}

    async def test_counts_each_name_of_a_list_that_stands_in_two_fields(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"mrn:\s*\d{8}")
        numbers = ["00123456"]

        checked = veto.validate_output("any_tool", {"other": numbers, "mrn": numbers})

        assert checked.output == {"other": ["00123456"], "mrn": ["[hidden]"]}

    async def test_keeps_the_type_of_a_dict(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        result = defaultdict(list, {"ann@example.com": ["bo@example.com"]})

        checked = veto.validate_output("any_tool", result)

        assert checked.output == {"[hidden]": ["[hidden]"]}
        assert checked.output["new"] == []
        assert veto.validate_output("any_tool", MappingProxyType(result)).output == {"[hidden]": ["[hidden]"]}

    async def test_redacts_fields_that_a_model_did_not_declare(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        given = Loose(name="Ann", **{"mail": "ann@example.com", "bo@example.com": "Bo"})

        checked = veto.validate_output("any_tool", given)

        assert isinstance(checked.output, Loose)
        assert checked.output.model_dump() == {"name": "Ann", "mail": "[hidden]", "[hidden]": "Bo"}
        assert given.model_dump() == {"name": "Ann", "mail": "ann@example.com", "bo@example.com": "Bo"}

    async def test_reads_a_model_that_holds_itself(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        root = Branch(email="ann@example.com")
        root.children.append(Branch(email="bo@example.com", children=[root]))

        checked = veto.validate_output("any_tool", root)

        assert checked.output.email == "[hidden]"
        assert checked.output.children[0].email == "[hidden]"
        assert checked.output.children[0].children[0] is checked.output
        assert root.children[0].email == "bo@example.com"

    @pytest.mark.parametrize(
        "result",
        [
            Member(name="Ann", email="ann@example.com"),
            Masked(email="ann@example.com"),
            {"rows": [Whole([Member(name="Ann", email="ann@example.com")])]},
        ],
    )
    async def test_redacts_what_python_prints_and_a_dump_does_not_show(self, tmp_path: Path, result: Any) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)

        checked = veto.validate_output("any_tool", result)

        assert str(checked.output) == str(result).replace("ann@example.com", "[hidden]") != str(result)

    @pytest.mark.parametrize("operator", ["contains", "ends_with", "matches"])
    async def test_blocks_what_python_prints_and_a_dump_does_not_show(self, tmp_path: Path, operator: str) -> None:
        veto = await _with_rule(tmp_path, "block", operator, "example.com", field="output.email")

        assert veto.validate_output("any_tool", Member(name="Ann", email="ann@example.com")).decision == "block"
        assert veto.validate_output("any_tool", Member(name="Ann", email="none")).decision == "allow"

    async def test_does_not_read_a_field_that_nothing_shows(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "block", "contains", "hunter2")

        assert veto.validate_output("any_tool", Member(name="Ann", email="", password="hunter2")).decision == "allow"

    async def test_compares_a_value_as_a_dump_shows_it(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "block", "not_equals", "admin", field="output.level")

        assert veto.validate_output("any_tool", Masked(email="none", level=1)).decision == "allow"
        assert veto.validate_output("any_tool", Masked(email="none", level=0)).decision == "block"

    @pytest.mark.parametrize("model", [LeftOut, Emptied])
    @pytest.mark.parametrize(
        ("field", "operator", "value"),
        [
            ("output.risk", "equals", 95),
            ("output.risk", "in", [95, 96]),
            ("output.risk", "greater_than", 80),
            ("output.level", "not_equals", "public"),
            ("output.level", "not_in", ["public"]),
            ("output.level", "not_contains", "public"),
            ("output.tags", "not_contains", "public"),
            ("output.tags", "length_greater_than", 1),
        ],
    )
    def test_compares_a_value_that_a_dump_leaves_out(self, model: Any, field: str, operator: str, value: Any) -> None:
        assert _decide(model(risk=95, level="internal", tags=["internal", "draft"]), field, operator, value) == "block"
        assert _decide(model(risk=10, level="public", tags=["public"]), field, operator, value) == "allow"

    @pytest.mark.parametrize("model", [LeftOut, Emptied])
    def test_compares_with_a_value_that_a_dump_leaves_out(self, model: Any) -> None:
        rule = {"field": "output.limit", "operator": "percent_of", "value": 200, "reference": "output.risk"}

        assert _decide(model(risk=10, level="", tags=[]), **rule) == "block"
        assert _decide(model(risk=95, level="", tags=[]), **rule) == "allow"

    @pytest.mark.parametrize(("operator", "value"), [("equals", 1), ("equals", "admin"), ("in", [1]), ("in", ["admin"])])
    def test_finds_a_value_in_the_form_of_the_dump_or_as_printed(self, operator: str, value: Any) -> None:
        assert _decide(Masked(email="none", level=1), "output.level", operator, value) == "block"
        assert _decide(Masked(email="none", level=0), "output.level", operator, value) == "allow"

    def test_compares_the_number_in_a_dump_when_the_printed_value_is_not_one(self) -> None:
        assert _decide(Invoice(total=Price(5000)), "output.total", "greater_than", 1000) == "block"
        assert _decide(Invoice(total=Price(12)), "output.total", "greater_than", 1000) == "allow"

    @pytest.mark.parametrize(("operator", "value"), [("not_equals", True), ("not_in", [True]), ("not_exists", None)])
    def test_does_not_miss_a_field_that_only_the_dump_has(self, operator: str, value: Any) -> None:
        assert _decide(Reply(user="ann"), "output.ok", operator, value) == "allow"
        assert _decide(Loose(name="Ann"), "output.ok", operator, value) == "block"

    async def test_reads_a_root_model_as_what_it_holds(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"mrn:\s*\d{8}")
        shared = Whole(12345678)
        result = {"id": shared, "mrn": Whole([shared, "none"]), "patient": Whole({"mrn": "00123456"})}

        checked = veto.validate_output("any_tool", result)

        assert checked.output == {
            "id": Whole(12345678),
            "mrn": Whole([Whole("[hidden]"), "none"]),
            "patient": Whole({"mrn": "[hidden]"}),
        }

    async def test_redacts_one_field_inside_a_root_model(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"\d{8}", field="output.patient.mrn")

        checked = veto.validate_output("any_tool", Whole({"patient": Whole({"mrn": Whole(12345678), "id": "87654321"})}))

        assert checked.output == Whole({"patient": Whole({"mrn": Whole("[hidden]"), "id": "87654321"})})

    async def test_leaves_what_a_model_holds_besides_its_fields(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        row = Branch(email="ann@example.com")
        state = vars(row)["_state"] = Note()

        checked = veto.validate_output("any_tool", row)

        assert checked.output.email == "[hidden]"
        assert vars(checked.output)["_state"] is state

    async def test_redacts_one_field_of_an_object(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL, field="output.contact.email")
        customer = Customer(name="ann@example.com", contact=Contact("ann@example.com"))

        checked = veto.validate_output("any_tool", customer)

        assert checked.output == Customer(name="ann@example.com", contact=Contact("[hidden]"))

    @pytest.mark.parametrize("account", ["12345678", 12345678, Decimal("12345678")])
    async def test_reads_a_number_in_the_field_a_rule_names(self, tmp_path: Path, account: Any) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"\d{8}", field="output.account")
        result = {"account": account, "created": 20261227}

        assert veto.validate_output("any_tool", result).output == {"account": "[hidden]", "created": 20261227}

    async def test_does_not_take_a_number_without_its_name_for_text(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"\d{8}")
        result = {"created": 20261227, 20261227: "x"}

        assert veto.validate_output("any_tool", result).output is result

    async def test_holds_back_a_result_it_cannot_read(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)

        checked = veto.validate_output("any_tool", {"email": "ann@example.com", "page": Closed()})

        assert checked.decision == "block"
        assert checked.output is None
        assert checked.reason == "The result can't be checked, because reading it failed. Veto's log says why."

    @pytest.mark.parametrize("result", [Greeting(user="ann"), Signature(user="ann"), Team(user="ann", members=[])])
    async def test_holds_back_what_it_cannot_redact(self, tmp_path: Path, result: Any) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)
        if isinstance(result, Team):
            result.members.append(result)

        checked = veto.validate_output("any_tool", result)

        assert checked.decision == "block"
        assert checked.output is None
        assert checked.reason == "Veto couldn't hide what this rule found in the result: A rule for results"

    async def test_holds_back_what_it_can_only_redact_in_part(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", EMAIL)

        checked = veto.validate_output("any_tool", {"email": "bo@example.com", "greeting": Greeting(user="ann")})

        assert checked.decision == "block"
        assert checked.output is None

    async def test_does_not_hold_back_a_result_for_a_group_that_did_not_match(self, tmp_path: Path) -> None:
        rule = {
            "id": "a-rule",
            "name": "A rule for results",
            "action": "redact",
            "redact_with": "[hidden]",
            "output_condition_groups": [
                [
                    {"field": "output.kind", "operator": "equals", "value": "internal"},
                    {"field": "output", "operator": "matches", "value": EMAIL},
                ],
                [{"field": "output.ssn", "operator": "matches", "value": r"\d{3}-\d{2}-\d{4}"}],
            ],
        }
        validator = OutputValidator(OutputValidatorOptions(logger=MagicMock(), get_rules_for_tool=lambda _: [rule]))
        result = {"kind": "public", "greeting": Greeting(user="ann"), "ssn": "123-45-6789"}

        assert validator.validate("any_tool", result).output == {**result, "ssn": "[hidden]"}
        assert validator.validate("any_tool", {**result, "kind": "internal"}).decision == "block"

    async def test_hides_text_for_a_rule_that_also_looks_at_the_day(self) -> None:
        rule = {
            "id": "a-rule",
            "name": "A rule for results",
            "action": "redact",
            "redact_with": "[hidden]",
            "output_conditions": [
                {"field": "context.day_of_week", "operator": "matches", "value": "[a-z]"},
                {"field": "output", "operator": "matches", "value": EMAIL},
            ],
        }
        validator = OutputValidator(OutputValidatorOptions(logger=MagicMock(), get_rules_for_tool=lambda _: [rule]))

        assert validator.validate("any_tool", {"email": "ann@example.com"}).output == {"email": "[hidden]"}

    async def test_holds_back_what_the_second_rule_cannot_hide_after_the_first_hid_what_it_looks_at(self) -> None:
        rules = [
            {
                "id": "kind",
                "name": "Kinds are hidden",
                "action": "redact",
                "output_conditions": [{"field": "output.kind", "operator": "matches", "value": "internal"}],
            },
            {
                "id": "internal-emails",
                "name": "Internal results show no email addresses",
                "action": "redact",
                "output_conditions": [
                    {"field": "output.kind", "operator": "equals", "value": "internal"},
                    {"field": "output", "operator": "matches", "value": EMAIL},
                ],
            },
        ]
        validator = OutputValidator(OutputValidatorOptions(logger=MagicMock(), get_rules_for_tool=lambda _: rules))

        checked = validator.validate("any_tool", {"kind": "internal", "greeting": Greeting(user="ann")})

        assert checked.decision == "block"
        assert checked.output is None

    async def test_does_not_take_text_it_cannot_hide_for_a_number_that_stays(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"\d{8}")
        result = [{"account": 12345678}, {"account": "87654321"}, Account(bank="1234", number="5678")]

        assert veto.validate_output("any_tool", result[:2]).output == [{"account": 12345678}, {"account": "[hidden]"}]
        assert veto.validate_output("any_tool", result).decision == "block"

    async def test_does_not_take_text_it_cannot_hide_for_the_same_text_in_another_field(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"\d{8}", field="output.mine")
        mine = [{"account": "87654321"}, Account(bank="1234", number="5678")]

        assert veto.validate_output("any_tool", {"other": {"account": "12345678"}, "mine": mine}).decision == "block"

    async def test_hides_a_value_found_by_its_label_next_to_one_found_in_the_text(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"mrn:\s*\d{8}")

        checked = veto.validate_output("any_tool", {"mrn": "00123456 (old MRN: 00999999)"})

        assert checked.output == {"mrn": "[hidden] (old [hidden])"}
        assert checked.redactions == 2

    async def test_does_not_hold_back_a_result_for_a_number_that_is_not_equal_to_itself(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", r"[\w@.: ]{6,}", field="output.email")

        checked = veto.validate_output("any_tool", Reading(email="ann@example.com"))

        assert checked.decision == "allow"
        assert checked.output.email == "[hidden]"

    async def test_shows_a_replacement_that_the_pattern_finds_too(self, tmp_path: Path) -> None:
        veto = await _with_rule(tmp_path, "redact", "matches", "[a-z]{6,}")

        checked = veto.validate_output("any_tool", {"keys": {"abcdefgh", "ijklmnop"}, "one": "qrstuvwx yz"})

        assert checked.output == {"keys": {"[hidden]"}, "one": "[hidden] yz"}

    @pytest.mark.parametrize("mode", ["log", "shadow"])
    async def test_log_and_shadow_mode_only_warn(self, tmp_path: Path, mode: str) -> None:
        veto = await _with_rule(tmp_path, "block", "contains", "top secret", mode=mode)

        async def read_file() -> str:
            return "TOP SECRET plan"

        [wrapped] = veto.wrap([read_file])

        assert await wrapped() == "TOP SECRET plan"
