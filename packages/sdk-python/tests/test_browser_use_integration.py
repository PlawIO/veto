"""wrap_browser_use() checks every action, whoever registered it."""

from __future__ import annotations

import sys
from importlib.metadata import PackageNotFoundError
from types import ModuleType, SimpleNamespace
from typing import Any, Optional

import pytest
from pydantic import BaseModel, create_model

from veto import Veto
from veto.integrations.browser_use import integration, wrap_browser_use
from veto.types.config import NamedValidator, ValidationContext, ValidationResult

RULES = [
    {
        "id": "no-scripts",
        "name": "No scripts on pages",
        "action": "block",
        "tools": ["evaluate"],
    },
    {
        "id": "limit-transfers",
        "name": "Limit transfers",
        "action": "block",
        "tools": ["transfer_funds"],
        "conditions": [{"field": "arguments.amount", "operator": "greater_than", "value": 1000}],
    },
    {
        "id": "ask-before-paying",
        "name": "Ask before paying",
        "action": "require_approval",
        "tools": ["pay"],
    },
]


class ActionResult(BaseModel):
    error: Optional[str] = None
    extracted_content: Optional[str] = None


class Tools:
    """Runs an action the way browser-use 0.x does."""

    def __init__(self) -> None:
        self.ran: list[tuple[str, Any]] = []

    async def act(self, action: BaseModel, browser_session: Any, **kwargs: Any) -> ActionResult:
        for name, params in action.model_dump(exclude_unset=True).items():
            if params is not None:
                self.ran.append((name, params))
                return ActionResult(extracted_content="done")
        return ActionResult()


@pytest.fixture(autouse=True)
def browser_use(monkeypatch: pytest.MonkeyPatch) -> None:
    service = ModuleType("browser_use.tools.service")
    service.Tools = Tools  # type: ignore[attr-defined]
    views = ModuleType("browser_use.agent.views")
    views.ActionResult = ActionResult  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "browser_use.tools.service", service)
    monkeypatch.setitem(sys.modules, "browser_use.agent.views", views)


def action(**actions: Any) -> BaseModel:
    model = create_model("ActionModel", **{name: (Optional[dict[str, Any]], None) for name in actions})  # type: ignore[call-overload]
    return model(**actions)


async def wrap(**options: Any) -> Any:
    validators = options.pop("validators", None)
    veto = Veto.from_rules(rules=RULES, validators=validators, log_level="silent")
    return await wrap_browser_use(veto, **options)


@pytest.mark.parametrize(
    ("name", "params", "says"),
    [
        ("evaluate", {"code": "steal()"}, "No scripts on pages"),
        ("transfer_funds", {"amount": 12000}, "Limit transfers"),
        ("pay", {"amount": 1}, "Ask before paying"),
    ],
)
async def test_checks_every_action(name: str, params: dict[str, Any], says: str) -> None:
    tools = await wrap()

    result = await tools.act(action(**{name: params}), browser_session=None)

    assert says in result.error
    assert tools.ran == []


async def test_runs_an_action_no_rule_stops() -> None:
    tools = await wrap()

    result = await tools.act(action(transfer_funds={"amount": 10}), browser_session=None)

    assert result.extracted_content == "done"
    assert tools.ran == [("transfer_funds", {"amount": 10})]


async def test_checks_the_action_that_is_going_to_run() -> None:
    tools = await wrap()

    result = await tools.act(action(done=None, evaluate={"code": "steal()"}), browser_session=None)

    assert "No scripts on pages" in result.error
    assert tools.ran == []


async def test_checks_only_the_actions_a_developer_lists() -> None:
    tools = await wrap(validated_actions={"evaluate"})

    assert (await tools.act(action(evaluate={"code": "steal()"}), browser_session=None)).error
    assert (await tools.act(action(transfer_funds={"amount": 12000}), browser_session=None)).error is None


async def test_runs_the_action_with_the_arguments_a_validator_changed() -> None:
    cap = NamedValidator(
        name="cap",
        validate=lambda ctx: ValidationResult(decision="modify", modified_arguments={"amount": 5}),
    )
    tools = await wrap(validators=[cap])

    await tools.act(action(transfer_funds={"amount": 10}), browser_session=None)

    assert tools.ran == [("transfer_funds", {"amount": 5})]


class TransferParams(BaseModel):
    to: str
    amount: int = 12000
    note: Optional[str] = None


class TransferAction(BaseModel):
    transfer_funds: Optional[TransferParams] = None


async def test_rules_see_a_default_the_model_left_out() -> None:
    tools = await wrap()

    result = await tools.act(TransferAction(transfer_funds={"to": "EXT-1"}), browser_session=None)

    assert "Limit transfers" in result.error
    assert tools.ran == []


async def test_a_validator_sees_the_defaults_and_can_change_them() -> None:
    seen = []

    def lower(context: ValidationContext) -> ValidationResult:
        seen.append(context.arguments)
        return ValidationResult(decision="modify", modified_arguments={**context.arguments, "amount": 5})

    tools = await wrap(validators=[NamedValidator(name="lower", priority=10, validate=lower)])

    await tools.act(TransferAction(transfer_funds={"to": "EXT-1"}), browser_session=None)

    assert seen[0] == {"to": "EXT-1", "amount": 12000}
    assert tools.ran == [("transfer_funds", {"to": "EXT-1", "amount": 5})]


async def test_an_allowed_action_only_gets_what_the_model_wrote() -> None:
    tools = await wrap()

    await tools.act(TransferAction(transfer_funds={"to": "EXT-1", "amount": 10}), browser_session=None)

    assert tools.ran == [("transfer_funds", {"to": "EXT-1", "amount": 10})]


@pytest.mark.parametrize(
    ("installed", "says"),
    [
        ("1.0.12", ["doesn't work with browser-use 1.0.12", "pip install 'browser-use<1'"]),
        ("0.6.1", ["needs browser-use 0.7 or later, and 0.6.1 is installed", "pip install 'browser-use<1'"]),
        (None, ["browser-use is required", "pip install 'browser-use<1'"]),
    ],
)
async def test_says_which_version_it_needs(
    installed: Optional[str], says: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def version(name: str) -> str:
        if installed is None:
            raise PackageNotFoundError(name)
        return installed

    monkeypatch.setattr(integration, "version", version)
    monkeypatch.setitem(sys.modules, "browser_use.tools.service", None)

    with pytest.raises(ImportError) as error:
        await wrap_browser_use(SimpleNamespace())  # type: ignore[arg-type]

    for phrase in says:
        assert phrase in str(error.value)


async def test_runs_the_action_with_what_a_validator_wrote_into_the_arguments() -> None:
    def cap(context: ValidationContext) -> ValidationResult:
        context.arguments["amount"] = 5
        return ValidationResult(decision="allow")

    tools = await wrap(validators=[NamedValidator(name="cap", validate=cap)])

    await tools.act(action(transfer_funds={"amount": 10}), browser_session=None)

    assert tools.ran == [("transfer_funds", {"amount": 5})]
