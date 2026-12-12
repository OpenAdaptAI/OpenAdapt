"""``get_handoff`` through the bridge for a run encrypted at rest (strict mode).

The Flow process is stubbed, but it leaves what a strict run leaves: a sealed
run folder whose report is ciphertext on disk, and the receipt written by the
same hook the CLI calls after a run (``receipt_after_run``).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from conftest import FlowCliStub  # noqa: E402
from test_handoff_e2e import WRITE_REPORT_READBACK, WRITE_REPORT_RESULTS, _registry  # noqa: E402

import openadapt_agent.runner as runner_mod  # noqa: E402
from openadapt_flow import at_rest, crypto, sealed_set  # noqa: E402
from openadapt_flow import handoff as h  # noqa: E402
from openadapt_flow.agent.bridge import AgentBridge  # noqa: E402
from openadapt_flow.agent.handoff_tools import HandoffTools  # noqa: E402
from openadapt_flow.offline_seal import signer_for  # noqa: E402
from openadapt_flow.receipt_record import receipt_after_run  # noqa: E402


class SealedRunStub(FlowCliStub):
    """`openadapt-flow run` under strict at rest, stubbed: a sealed run folder."""

    def __init__(self, env: dict[str, str], **kwargs):
        super().__init__(**kwargs)
        self.env = env
        self.notes: list[str | None] = []

    def __call__(self, cmd, *args, **kwargs):
        import subprocess

        self.calls.append(list(cmd))
        run_dir = Path(cmd[cmd.index("--run-dir") + 1])
        with sealed_set.writing(run_dir, "run", crypto.resolve_key(None)):
            sealed_set.write_text(run_dir / "report.json", json.dumps(self.report))
        self.notes.append(receipt_after_run(run_dir, env=self.env))
        return subprocess.CompletedProcess(cmd, self.exit_code, stdout="", stderr="")


@pytest.fixture()
def strict_env(tmp_path, monkeypatch):
    for name in (
        at_rest.OPT_OUT_ENV,
        at_rest.ENCRYPT_ENV,
        crypto.ENV_KEY,
        sealed_set.RECORDING_ENV_KEY,
        "OPENADAPT_POLICY",
        "OPENADAPT_RECEIPT",
        "OPENADAPT_SEAL_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    env = {
        "OPENADAPT_SEAL_HOME": str(tmp_path / "seal-home"),
        at_rest.HOME_ENV: str(tmp_path / "at-rest-home"),
        at_rest.MODE_ENV: "strict",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    at_rest._reset_for_tests()
    yield env
    at_rest._reset_for_tests()


@pytest.mark.parametrize("public", [False, True])
def test_a_strict_run_hands_off_its_receipt_through_the_bridge(
    monkeypatch, bundles_root, runner_config, success_report, strict_env, public
):
    signer = signer_for(Path(strict_env["OPENADAPT_SEAL_HOME"]))
    report = dict(
        success_report,
        results=WRITE_REPORT_RESULTS,
        readback=WRITE_REPORT_READBACK,
        started_at="2026-11-21T01:02:03Z",
        change_ledger=[],
    )
    stub = SealedRunStub(strict_env, exit_code=0, report=report)
    monkeypatch.setattr(runner_mod, "_run_flow_process", stub)
    bridge = AgentBridge(bundles_root, runner_config, allow_run=True, mode="production")
    bridge.handoffs = HandoffTools(registry=_registry(signer), signer=signer)

    workflow = next(iter(bridge.catalog))
    result = bridge.dispatch(
        "run_workflow",
        {"workflow": workflow, "inputs": {"note": "x"}, "request_id": "strict-0001"},
    )
    assert stub.notes and str(stub.notes[0]).startswith("receipt:"), stub.notes
    run_dir = Path(runner_config.runs_dir) / result["run_id"]
    assert sealed_set.is_sealed(run_dir)
    assert not (run_dir / "report.json").exists()

    doc = bridge.dispatch("get_handoff", {"run_id": result["run_id"], "public": public})
    verdict = h.verify_handoff(doc, _registry(signer))
    assert verdict.ok, verdict.to_dict()
    assert verdict.payload["bound"] is True
    # The receipt says what the run's report says; never upgraded.
    assert verdict.outcome == "VERIFIED"
    assert doc["payload"]["content"]["outcome"] == result["outcome"]
    sealed_set.open_set(run_dir).verify_all()
