"""Veto contacts a server only when the user chose one."""

import ast
import asyncio
import re
import socket
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Optional

import pytest

import veto as veto_package
from veto import ToolCallDeniedError, Veto, VetoOptions, protect
from veto.core.protect import _reset_protect_cache_for_tests
from veto.rules.policy_ir_schema import POLICY_IR_V1_SCHEMA

RULES = """
version: "1.0"
rules:
  - id: limit-transfers
    name: Limit transfers
    action: block
    tools: [transfer_funds]
    conditions:
      - field: arguments.amount
        operator: greater_than
        value: 1000
"""

BROKEN_CONFIG = "validation:\n  mode: local\n rules: [\n"

NO_CHOICE = {
    "no-config": (None, None),
    "rules-only": (None, RULES),
    "no-validation-mode": ('version: "1.0"\nmode: strict\n', RULES),
    "empty-config": ("", RULES),
    "broken-config": (BROKEN_CONFIG, RULES),
    "config-is-a-list": ("- mode: strict\n", RULES),
    "unsupported-validation-mode": ("validation:\n  mode: remote\n", RULES),
}


@pytest.fixture(autouse=True)
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every host that gets looked up, and refuse the lookup."""
    for name in ("VETO_API_KEY", "VETO_API_URL", "VETO_MODE"):
        monkeypatch.delenv(name, raising=False)

    hosts: list[str] = []

    def refuse(host: Any, *args: Any, **kwargs: Any) -> Any:
        hosts.append(host)
        raise socket.gaierror(socket.EAI_NONAME, "refused by the test")

    real_sleep = asyncio.sleep

    async def no_delay(*args: Any, **kwargs: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(asyncio, "sleep", no_delay)
    _reset_protect_cache_for_tests()
    return hosts


@dataclass
class TransferTool:
    name: str = "transfer_funds"
    description: str = "Move money"
    ran_with: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.handler = self._run_transfer

    def _run_transfer(self, arguments: dict[str, Any]) -> str:
        self.ran_with.append(arguments)
        return "sent"


def write_project(root: Path, config: Optional[str], rules: Optional[str]) -> Path:
    veto_dir = root / "veto"
    veto_dir.mkdir()
    if config is not None:
        (veto_dir / "veto.config.yaml").write_text(config, encoding="utf-8")
    if rules is not None:
        (veto_dir / "rules").mkdir()
        (veto_dir / "rules" / "transfers.yaml").write_text(rules, encoding="utf-8")
    return veto_dir


async def init(veto_dir: Path, **options: Any) -> Veto:
    return await Veto.init(
        VetoOptions(config_dir=str(veto_dir), log_level="silent", **options)
    )


@pytest.mark.parametrize("setup", NO_CHOICE)
async def test_refuses_without_a_request_when_no_server_was_chosen(
    setup: str, tmp_path: Path, lookups: list[str]
) -> None:
    veto_dir = write_project(tmp_path, *NO_CHOICE[setup])
    veto = await init(veto_dir)
    tool = TransferTool()

    guarded = await veto.guard("transfer_funds", {"amount": 50})
    with pytest.raises(ToolCallDeniedError) as denied:
        await veto.wrap([tool])[0].handler({"amount": 50})
    await veto.close()

    assert lookups == []
    assert tool.ran_with == []
    assert guarded.decision == "deny"
    assert str(veto_dir / "veto.config.yaml") in (guarded.reason or "")
    assert guarded.reason in str(denied.value)


@pytest.mark.parametrize("setup", ["rules-only", "no-validation-mode", "broken-config"])
async def test_protect_refuses_without_a_request_when_no_server_was_chosen(
    setup: str, tmp_path: Path, lookups: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    write_project(tmp_path, *NO_CHOICE[setup])
    monkeypatch.chdir(tmp_path)
    tool = TransferTool()

    safe = await protect(tool, log_level="silent")
    with pytest.raises(ToolCallDeniedError):
        await safe.handler({"amount": 50})

    assert lookups == []
    assert tool.ran_with == []


@pytest.mark.parametrize("mode", ["log", "shadow"])
@pytest.mark.parametrize("setup", ["no-config", "broken-config"])
async def test_log_and_shadow_run_the_tool_and_report_the_refusal(
    setup: str, mode: str, tmp_path: Path, lookups: list[str]
) -> None:
    veto = await init(write_project(tmp_path, *NO_CHOICE[setup]), mode=mode)
    tool = TransferTool()

    assert await veto.wrap([tool])[0].handler({"amount": 50}) == "sent"

    assert lookups == []
    assert tool.ran_with == [{"amount": 50}]
    assert veto.get_history_stats().total_calls == 1
    assert "veto.config.yaml" in veto.export_decisions("json")


async def test_startup_says_how_to_choose(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    veto_dir = write_project(tmp_path, None, RULES)

    await Veto.init(VetoOptions(config_dir=str(veto_dir)))

    printed = "".join(capsys.readouterr())
    assert "validation: {mode: local}" in printed
    assert "VETO_API_KEY" not in printed


@pytest.mark.parametrize(
    "options", [{}, {"validation_mode": "cloud"}], ids=["key-only", "cloud-in-code"]
)
@pytest.mark.parametrize("config", [BROKEN_CONFIG, None], ids=["broken", "dangling"])
async def test_api_key_does_not_override_a_config_that_cannot_be_read(
    config: Optional[str],
    options: dict[str, Any],
    tmp_path: Path,
    lookups: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VETO_API_KEY", "test-key")
    veto_dir = write_project(tmp_path, config, RULES)
    if config is None:
        (veto_dir / "veto.config.yaml").symlink_to(tmp_path / "not-mounted.yaml")
    veto = await init(veto_dir, **options)

    result = await veto.guard("transfer_funds", {"amount": 50})
    await veto.close()

    assert lookups == []
    assert result.decision == "deny"
    assert str(veto_dir / "veto.config.yaml") in (result.reason or "")


async def test_api_key_does_not_override_an_unsupported_validation_mode(
    tmp_path: Path, lookups: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VETO_API_KEY", "test-key")
    veto = await init(
        write_project(tmp_path, *NO_CHOICE["unsupported-validation-mode"])
    )

    result = await veto.guard("transfer_funds", {"amount": 50})
    await veto.close()

    assert lookups == []
    assert result.decision == "deny"
    assert "'remote'" in (result.reason or "")


async def test_server_named_in_code_is_used_when_the_config_cannot_be_read(
    tmp_path: Path, lookups: list[str]
) -> None:
    veto = await init(
        write_project(tmp_path, BROKEN_CONFIG, RULES),
        validation_mode="cloud",
        base_url="https://pdp.example",
    )

    await veto.guard("transfer_funds", {"amount": 50})
    await veto.close()

    assert set(lookups) == {"pdp.example"}


async def test_unknown_validation_mode_in_code_is_not_treated_as_cloud(
    tmp_path: Path, lookups: list[str]
) -> None:
    veto = await init(
        write_project(tmp_path, None, RULES),
        api_key="test-key",
        validation_mode="Local",
    )

    result = await veto.guard("transfer_funds", {"amount": 50})
    await veto.close()

    assert lookups == []
    assert result.decision == "deny"
    assert "'Local'" in (result.reason or "")


OWN_SERVER = "cloud:\n  baseUrl: https://pdp.example\n"


@pytest.mark.parametrize(
    ("options", "env", "config", "host"),
    [
        ({"api_key": "k"}, {}, None, "api.veto.so"),
        ({}, {"VETO_API_KEY": "k"}, None, "api.veto.so"),
        ({}, {}, "cloud:\n  apiKey: k\n", "api.veto.so"),
        ({"validation_mode": "cloud"}, {}, None, "api.veto.so"),
        ({}, {}, "validation:\n  mode: cloud\n", "api.veto.so"),
        ({"base_url": "https://pdp.example"}, {}, None, "pdp.example"),
        ({}, {"VETO_API_URL": "https://pdp.example"}, None, "pdp.example"),
        ({}, {}, OWN_SERVER, "pdp.example"),
        ({}, {}, "validation:\n  mode: cloud\n" + OWN_SERVER, "pdp.example"),
        ({"api_key": "k"}, {}, OWN_SERVER, "pdp.example"),
        ({"validation_mode": "cloud"}, {}, OWN_SERVER, "pdp.example"),
    ],
)
async def test_contacts_only_the_chosen_server(
    options: dict[str, Any],
    env: dict[str, str],
    config: Optional[str],
    host: str,
    tmp_path: Path,
    lookups: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    veto = await init(write_project(tmp_path, config, RULES), **options)

    result = await veto.guard("transfer_funds", {"amount": 50})
    await veto.close()

    assert set(lookups) == {host}
    assert result.decision == "deny"


@pytest.mark.parametrize("env_key", [None, "test-key"])
async def test_local_validation_never_makes_a_request(
    env_key: Optional[str],
    tmp_path: Path,
    lookups: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if env_key:
        monkeypatch.setenv("VETO_API_KEY", env_key)
    veto = await init(write_project(tmp_path, "validation:\n  mode: local\n", RULES))
    tool = TransferTool()
    safe = veto.wrap([tool])[0]

    assert await safe.handler({"amount": 50}) == "sent"
    with pytest.raises(ToolCallDeniedError):
        await safe.handler({"amount": 12_000})

    assert lookups == []
    assert tool.ran_with == [{"amount": 50}]


@pytest.mark.parametrize(
    ("options", "hosts"),
    [({"validation_mode": "local"}, set()), ({"api_key": "k"}, {"api.veto.so"})],
)
async def test_browser_use_shares_tool_schemas_only_with_a_chosen_server(
    options: dict[str, Any],
    hosts: set[str],
    tmp_path: Path,
    lookups: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Tools:
        def __init__(self) -> None:
            click = SimpleNamespace(name="click", description="Click", param_model=None)
            self.registry = SimpleNamespace(
                registry=SimpleNamespace(actions={"click": click})
            )

    service = ModuleType("browser_use.tools.service")
    service.Tools = Tools  # type: ignore[attr-defined]
    views = ModuleType("browser_use.agent.views")
    views.ActionResult = SimpleNamespace  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "browser_use.tools.service", service)
    monkeypatch.setitem(sys.modules, "browser_use.agent.views", views)
    from veto.integrations.browser_use import wrap_browser_use

    veto = await init(write_project(tmp_path, None, RULES), **options)
    await wrap_browser_use(veto)
    await veto.close()

    assert set(lookups) == hosts


#: Hosts in the package that aren't Veto's: this machine, a project the guides link to, and the
#: model providers a project can choose.
OTHER_HOSTS = {
    "localhost",
    "github.com",
    "api.anthropic.com",
    "api.openai.com",
    "generativelanguage.googleapis.com",
    "openrouter.ai",
}


def list_texts(path: Path) -> list[str]:
    """The text in a file that the package uses or shows, without Python comments and docstrings."""
    content = path.read_text(encoding="utf-8")
    if path.suffix != ".py":
        return [content]

    tree = ast.parse(content)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    ]


def test_every_default_address_is_on_veto_so() -> None:
    schema_names = {POLICY_IR_V1_SCHEMA["$id"], POLICY_IR_V1_SCHEMA["$schema"]}
    package = Path(veto_package.__file__).parent
    found = {
        (host, str(path.relative_to(package)))
        for path in package.rglob("*")
        if path.suffix in (".py", ".md", ".yaml", ".json")
        for text in list_texts(path)
        if text not in schema_names
        for host in re.findall(r"https?://([\w.-]+)", text)
    }

    assert ("api.veto.so", "cloud/client.py") in found
    assert [
        (host, path)
        for host, path in sorted(found)
        if host not in OTHER_HOSTS and host != "veto.so" and not host.endswith(".veto.so")
    ] == []
