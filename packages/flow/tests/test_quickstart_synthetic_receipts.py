"""The launcher quickstart's synthetic-run receipts against this Flow.

Launcher CI runs the root tests against the released openadapt-flow, so the
demo-key seam between ``openadapt.quickstart`` and this tree is checked here,
without a browser.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from openadapt_types import receipt as r

from openadapt_flow.ir import RunReport
from openadapt_flow.offline_seal import demo_signer_for, seal_home, signer_for

engine = pytest.importorskip(
    "openadapt.quickstart.engine", reason="needs the in-tree launcher"
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "seal-home"))
    monkeypatch.delenv("OPENADAPT_SEAL_KEY", raising=False)
    monkeypatch.delenv("OPENADAPT_RECEIPT", raising=False)


def _facts(tmp_path: Path, name: str):
    run = tmp_path / name
    run.mkdir()
    RunReport(
        workflow_name="mockmed",
        started_at="2026-11-20T23:14:00Z",
        execution_profile="demo",
        execution_outcome="VERIFIED",
        results=[],
    ).save(run)
    return engine.RunFacts(
        index=1,
        note="Synthetic note",
        run_dir=run,
        execution_outcome="VERIFIED",
        transaction_outcome=None,
        checked=True,
        records=0,
        model_calls=0,
        cost_usd=0.0,
        effects_required=1,
        effects_confirmed=1,
        seconds=1.0,
    )


def _signers(run: Path) -> list[str]:
    envelope = json.loads((run / r.RECEIPT_FILE).read_bytes())
    return [s["keyid"] for s in envelope["signatures"]]


def test_a_synthetic_quickstart_run_is_signed_with_the_demo_key(tmp_path):
    demo, seal = demo_signer_for(seal_home()), signer_for(seal_home())
    mock = _facts(tmp_path, "mock")
    sealed = engine.seal_runs([mock], synthetic=True)
    assert sealed == engine.SealFacts(demo.key_id, 1, verified_runs=(mock.run_dir,))
    assert _signers(mock.run_dir) == [demo.key_id] != [seal.key_id]
    assert not (mock.run_dir / "seal.json").exists()

    real = _facts(tmp_path, "real")
    assert engine.write_run_receipts([real.run_dir]) == 1
    assert _signers(real.run_dir) == [seal.key_id]
