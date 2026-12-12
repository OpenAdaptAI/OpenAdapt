"""Sandbox runs never carry a receipt, over MCP or A2A, and say why.

A ``record/run/v1`` receipt has no field that marks a run as synthetic, and a
receiver's own key registry, not the signed statement, decides what a key
means. A receipt for a sandbox run, signed with this computer's key, would
read like proof about a real system, so ``get_handoff`` refuses sandbox runs
before it reads any run folder.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("a2a.server.routes")
pytest.importorskip("uvicorn")
pytest.importorskip("cryptography")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from openadapt_types import receipt as r  # noqa: E402
from test_handoff_e2e import (  # noqa: E402
    WRITE_REPORT_READBACK,
    WRITE_REPORT_RESULTS,
    _registry,
    _result_from,
    _send,
    _serve_a2a,
)

from openadapt_agent.bridge import AgentBridge, BridgeError  # noqa: E402
from openadapt_agent.runner import RunnerConfig  # noqa: E402
from openadapt_agent.sandbox import SANDBOX_WORKFLOW, SandboxEngine  # noqa: E402
from openadapt_flow import handoff as h  # noqa: E402
from openadapt_flow.agent.handoff_tools import (  # noqa: E402
    NO_PROVENANCE,
    SANDBOX_NO_RECEIPT,
    HandoffTools,
)
from openadapt_flow.receipt_record import write_receipt_record  # noqa: E402
from openadapt_flow.seal_keys import SoftwareSigner  # noqa: E402


@pytest.fixture()
def signer():
    return SoftwareSigner(Ed25519PrivateKey.generate(), "generated")


@pytest.fixture()
def sandbox_bridge(tmp_path, signer):
    runs = tmp_path / "sandbox"
    engine = SandboxEngine(runs, engine="simulated")
    bridge = AgentBridge(None, RunnerConfig(runs_dir=runs), sandbox=engine, mode="sandbox")
    bridge.handoffs = HandoffTools(registry=_registry(signer), signer=signer)
    yield bridge
    engine.close()


def _run(bridge, request_id):
    return bridge.dispatch(
        "run_workflow",
        {
            "workflow": SANDBOX_WORKFLOW,
            "inputs": {"note": "Synthetic follow-up"},
            "request_id": request_id,
        },
    )


def _plant_receipt(run_dir: Path, signer) -> None:
    """A real signed receipt in a sandbox run's folder (no sandbox path writes one)."""
    run_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "workflow_name": SANDBOX_WORKFLOW,
        "execution_outcome": "VERIFIED",
        "run_id": run_dir.name,
        "started_at": "2026-11-21T01:02:03Z",
        "change_ledger": [],
        "results": WRITE_REPORT_RESULTS,
        "readback": WRITE_REPORT_READBACK,
    }
    (run_dir / "report.json").write_text(json.dumps(report))
    write_receipt_record(run_dir, signer=signer, flow_version="3.4.0")
    assert (run_dir / r.RECEIPT_FILE).is_file()


@pytest.mark.parametrize("public", [False, True])
def test_a_sandbox_run_never_carries_a_receipt_and_says_why(sandbox_bridge, signer, public):
    result = _run(sandbox_bridge, "sandbox-handoff-1")
    assert result["mode"] == "sandbox" and result["outcome"] == "done"
    # Even with a real signed receipt in the run's folder, the result never
    # travels with one.
    _plant_receipt(Path(sandbox_bridge.runner_config.runs_dir) / result["run_id"], signer)
    assert "get_handoff" in [spec.name for spec in sandbox_bridge.list_tool_specs()]
    with pytest.raises(BridgeError) as caught:
        sandbox_bridge.dispatch("get_handoff", {"run_id": result["run_id"], "public": public})
    assert SANDBOX_NO_RECEIPT in str(caught.value)


def test_a2a_sandbox_artifact_says_why_it_has_no_receipt(sandbox_bridge):
    with _serve_a2a(sandbox_bridge) as url:
        task = asyncio.run(
            _send(
                url,
                {
                    "skill": SANDBOX_WORKFLOW,
                    "inputs": {"note": "Synthetic follow-up"},
                    "request_id": "sandbox-a2a-0001",
                },
            )
        )
    assert _result_from(task)["mode"] == "sandbox"
    parts = [part for artifact in task.artifacts for part in artifact.parts]
    assert not [p for p in parts if p.HasField("raw") and p.media_type == h.MEDIA_TYPE]
    texts = [p.text for p in parts if p.HasField("text")]
    assert any(SANDBOX_NO_RECEIPT in text for text in texts), texts


# -- provenance comes from the stored record, not the server's current mode --


def _production_bridge(bundles_root, runs, signer):
    bridge = AgentBridge(
        bundles_root, RunnerConfig(runs_dir=runs), allow_run=True, mode="production"
    )
    bridge.handoffs = HandoffTools(registry=_registry(signer), signer=signer)
    return bridge


def _orphan(bridge, run_id, mode):
    """A run record left running by a process that is gone (pid None)."""
    store = bridge.service.store
    record = store.new_record(
        request_id=f"req-{run_id}", workflow=SANDBOX_WORKFLOW, mode="sandbox", run_id=run_id
    )
    if mode is None:
        del record["mode"]
    else:
        record["mode"] = mode
    record["pid"] = None
    store.write(record)
    return record


@pytest.mark.parametrize("public", [False, True])
def test_a_finished_sandbox_run_reopened_under_production_never_carries_a_receipt(
    sandbox_bridge, bundles_root, signer, public
):
    result = _run(sandbox_bridge, "sandbox-restart-1")
    runs = Path(sandbox_bridge.runner_config.runs_dir)
    _plant_receipt(runs / result["run_id"], signer)
    production = _production_bridge(bundles_root, runs, signer)
    reopened = production.dispatch("get_run", {"run_id": result["run_id"], "wait_seconds": 0})
    assert reopened["mode"] == "sandbox"
    with pytest.raises(BridgeError) as caught:
        production.dispatch("get_handoff", {"run_id": result["run_id"], "public": public})
    assert SANDBOX_NO_RECEIPT in str(caught.value)


def test_an_interrupted_sandbox_run_recovered_under_production_keeps_its_mode(
    bundles_root, tmp_path, signer
):
    runs = tmp_path / "runs"
    production = _production_bridge(bundles_root, runs, signer)
    run_id = "run-sandbox-orphan-1"
    _orphan(production, run_id, "sandbox")
    # A genuine receipt for this run's own report sits in its folder.
    _plant_receipt(runs / run_id, signer)
    # Restarted under production: get_run rebuilds the interrupted result
    # from the stored record, which ran in sandbox mode.
    result = production.dispatch("get_run", {"run_id": run_id, "wait_seconds": 0})
    assert result["reason"] == "interrupted" and result["mode"] == "sandbox"
    stored = production.service.store.read(run_id)
    assert stored["state"] == "finished" and stored["mode"] == "sandbox"
    assert stored["result"]["mode"] == "sandbox"
    with pytest.raises(BridgeError) as caught:
        production.dispatch("get_handoff", {"run_id": run_id})
    assert SANDBOX_NO_RECEIPT in str(caught.value)


@pytest.mark.parametrize("mode", [None, "staging"])
def test_a_run_record_without_a_known_mode_never_carries_a_receipt(
    bundles_root, tmp_path, signer, mode
):
    runs = tmp_path / "runs"
    production = _production_bridge(bundles_root, runs, signer)
    run_id = "run-no-provenance-1"
    _orphan(production, run_id, mode)
    _plant_receipt(runs / run_id, signer)
    production.dispatch("get_run", {"run_id": run_id, "wait_seconds": 0})
    stored = production.service.store.read(run_id)
    assert stored["state"] == "finished" and stored.get("mode") == mode
    with pytest.raises(BridgeError) as caught:
        production.dispatch("get_handoff", {"run_id": run_id})
    assert NO_PROVENANCE in str(caught.value)


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"state": "running", "mode": "production"},
        {"state": "finished", "mode": "attended"},  # disagrees with the result
        {"state": "finished"},
    ],
)
def test_get_handoff_needs_a_finished_record_whose_mode_matches(tmp_path, signer, record):
    run = tmp_path / "run-direct-1"
    _plant_receipt(run, signer)
    with pytest.raises(BridgeError) as caught:
        HandoffTools(registry=_registry(signer), signer=signer).get(
            run.name,
            public=False,
            result_for=lambda _run_id: {"outcome": "done", "mode": "production"},
            run_dir_for=lambda _run_id: run,
            record_for=lambda _run_id: record,
        )
    assert NO_PROVENANCE in str(caught.value)
