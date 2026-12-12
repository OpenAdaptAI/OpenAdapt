"""The README's first receipt: save it from `openadapt.wrap`, then verify it.

`f.last_receipt.save("receipt.json")` writes the file, and both
`openadapt verify receipt.json` and `openadapt verify receipt receipt.json`
check it with the key pinned on this computer.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

import openadapt
from openadapt.cli import main
from openadapt.trust_init import init_trust_key


def _save_chart_note(patient_id: str, note: str) -> dict:
    return {"saved": True}


@pytest.fixture
def receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    trust = tmp_path / "trust"
    monkeypatch.setenv("OPENADAPT_TRUST_DIR", str(trust))
    init_trust_key(key_dir=trust, storage="file")
    safe_save = openadapt.wrap(
        _save_chart_note,
        pinned={"patient_id": "PT-104"},
        check=lambda out, *a, **kw: out.get("saved") is True,
    )
    safe_save(patient_id="PT-104", note="Follow-up scheduled")
    path = safe_save.last_receipt.save(tmp_path / "receipt.json")
    assert path == tmp_path / "receipt.json"
    assert json.loads(path.read_text()) == safe_save.last_receipt.to_dict()
    assert json.loads(safe_save.last_receipt.to_json()) == json.loads(path.read_text())
    return path


@pytest.mark.parametrize(
    "argv", [["verify"], ["verify", "receipt"]], ids=["verify", "verify-receipt"]
)
def test_both_spellings_verify_a_saved_receipt(receipt: Path, argv: list[str]) -> None:
    pytest.importorskip("openadapt_flow")
    result = CliRunner().invoke(main, [*argv, str(receipt)])
    assert result.exit_code == 0, result.output
    assert "Signed by this computer" in result.output


@pytest.mark.parametrize(
    "argv", [["verify"], ["verify", "receipt"]], ids=["verify", "verify-receipt"]
)
def test_both_spellings_reject_an_edited_receipt(
    receipt: Path, argv: list[str]
) -> None:
    pytest.importorskip("openadapt_flow")
    body = json.loads(receipt.read_text())
    body["outcome"] = "refuted"
    receipt.write_text(json.dumps(body))
    result = CliRunner().invoke(main, [*argv, str(receipt)])
    assert result.exit_code != 0, result.output
    assert "Not verified" in result.output


def test_dir_lists_the_lazy_exports() -> None:
    names = dir(openadapt)
    for name in ("wrap", "WrapReceipt", "WriteAheadSagaLog", "__version__"):
        assert name in names
