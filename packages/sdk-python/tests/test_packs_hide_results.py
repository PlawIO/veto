"""What a pack hides in results. TypeScript runs the same cases from conformance/fixtures/policy-packs."""

from pathlib import Path
from typing import Any

import pytest
import yaml

from veto import Veto, VetoOptions

CASES = yaml.safe_load(
    (Path(__file__).resolve().parents[3] / "conformance" / "fixtures" / "policy-packs" / "results.yaml").read_text(
        encoding="utf-8"
    )
)


async def _extend(folder: Path, pack: str) -> Veto:
    (folder / "rules").mkdir()
    (folder / "veto.config.yaml").write_text(
        'version: "1.0"\nmode: strict\nvalidation:\n  mode: local\nlogging:\n  level: silent\n', encoding="utf-8"
    )
    (folder / "rules" / "pack.yaml").write_text(f'version: "1.0"\nextends: "@veto/{pack}"\n', encoding="utf-8")
    return await Veto.init(VetoOptions(config_dir=str(folder)))


@pytest.mark.parametrize("case", CASES, ids=lambda case: f"{case['pack']} leaves {case['expected']}")
async def test_a_pack_hides_what_it_says(tmp_path: Path, case: dict[str, Any]) -> None:
    veto = await _extend(tmp_path, case["pack"])

    checked = veto.validate_output(case["tool"], case["result"])

    assert checked.decision == "allow"
    assert checked.output == case["expected"]


async def test_data_access_leaves_the_results_of_tools_it_does_not_list_alone(tmp_path: Path) -> None:
    veto = await _extend(tmp_path, "data-access")

    assert veto.validate_output("list_contacts", "ann@example.com").output == "ann@example.com"


@pytest.mark.parametrize(
    "start",
    [("sk-", "proj-"), ("sk-", "ant-api03-"), ("sk_", "live_"), ("ghp", "_"), ("github", "_pat_"), ("xoxb", "-"), ("AIza", "Sy")],
)
async def test_soc2_lite_hides_a_key_by_its_first_letters(tmp_path: Path, start: tuple[str, str]) -> None:
    veto = await _extend(tmp_path, "soc2-lite")
    key = "".join([*start, "a1B2" * 12])

    assert veto.validate_output("read_file", f"Use {key} for now.").output == "Use [REDACTED_SECRET] for now."
