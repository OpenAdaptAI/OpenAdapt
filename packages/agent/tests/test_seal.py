"""sealed:true only for a verified run whose Cloud Seal verifies against pinned keys."""

from __future__ import annotations

import base64
import json

from conftest import FlowCliStub
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import openadapt_agent.runner as runner_mod
from openadapt_agent.runner import FlowRunner
from openadapt_agent.seal import _canonical, _key_id, parse_registry, receipt_sha256, run_is_sealed

RUN = "run-0001-test"


def _key():
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return private, {"key_id": _key_id(raw), "public_key": base64.b64encode(raw).decode(), "status": "active"}


def _sealed_receipt(private, entry, *, execution_id=RUN, outcome="verified", **extra):
    receipt = {"schema_version": "openadapt.execute-evidence-receipt/v1", "execution_id": execution_id, "outcome": outcome, **extra}
    sig = {
        "schema": "openadapt.seal-signature/v1", "issuer": "openadapt-cloud", "algorithm": "ed25519",
        "key_id": entry["key_id"], "receipt_sha256": receipt_sha256(receipt), "run_id": execution_id,
        "issued_at": "2026-10-14T12:00:00Z",
    }
    payload = b"openadapt.seal-signature/v1\0" + _canonical(sig).encode()
    sig["signature"] = base64.b64encode(private.sign(payload)).decode()
    return {**receipt, "seal_signature": sig}


def test_only_a_verifying_seal_counts() -> None:
    private, entry = _key()
    registry = parse_registry({"keys": [entry]})
    good = {"execute_receipt": _sealed_receipt(private, entry)}
    assert run_is_sealed(good, run_id=RUN, execution_outcome="VERIFIED", registry=registry)
    # Every other case is unsealed.
    assert not run_is_sealed(good, run_id=RUN, execution_outcome="VERIFIED", registry=[])
    assert not run_is_sealed(good, run_id=RUN, execution_outcome="HALTED", registry=registry)
    assert not run_is_sealed(good, run_id="other-run", execution_outcome="VERIFIED", registry=registry)
    tampered = {"execute_receipt": {**good["execute_receipt"], "outcome": "rolled_back_verified"}}
    assert not run_is_sealed(tampered, run_id=RUN, execution_outcome="VERIFIED", registry=registry)
    other_private, _ = _key()
    forged = {"execute_receipt": _sealed_receipt(other_private, entry)}
    assert not run_is_sealed(forged, run_id=RUN, execution_outcome="VERIFIED", registry=registry)
    unsigned = {"execute_receipt": {k: v for k, v in good["execute_receipt"].items() if k != "seal_signature"}}
    assert not run_is_sealed(unsigned, run_id=RUN, execution_outcome="VERIFIED", registry=registry)
    revoked = parse_registry([dict(entry, status="revoked", revoked_at="2026-01-01T00:00:00Z")])
    assert not run_is_sealed(good, run_id=RUN, execution_outcome="VERIFIED", registry=revoked)


def test_runner_reports_sealed_only_with_pinned_keys(monkeypatch, tmp_path, runner_config, bundle_dir, success_report) -> None:
    private, entry = _key()
    success_report.update({"execution_profile": "standard", "execution_outcome": "VERIFIED", "production_eligible": True})
    monkeypatch.setattr(runner_mod, "_run_flow_process", FlowCliStub(exit_code=0, report=success_report))
    outcome = FlowRunner(runner_config).run(workflow="demo_triage", bundle_dir=bundle_dir, params={"note": "hello"})
    assert outcome.status == "success"
    outcome.report = dict(outcome.report or {}, execute_receipt=_sealed_receipt(private, entry, execution_id=outcome.run_id))

    monkeypatch.delenv("OPENADAPT_SEAL_KEYS_PATH", raising=False)
    monkeypatch.delenv("OPENADAPT_SEAL_KEYS_JSON", raising=False)
    payload = outcome.to_dict()
    assert payload["sealed"] is False and payload["proof"] == "local" and payload["outcome"] == "done"

    keys = tmp_path / "seal-keys.json"
    keys.write_text(json.dumps({"keys": [entry]}))
    monkeypatch.setenv("OPENADAPT_SEAL_KEYS_PATH", str(keys))
    payload = outcome.to_dict()
    assert payload["sealed"] is True and payload["proof"] == "sealed" and payload["outcome"] == "done"

    # A receipt from Cloud's synthetic acceptance target, or one whose signed
    # marker Cloud doesn't issue, never makes this run's result sealed.
    for marker in ("execute-synthetic-target-v1", "production"):
        outcome.report = dict(outcome.report, execute_receipt=_sealed_receipt(
            private, entry, execution_id=outcome.run_id, synthetic_target=marker))
        payload = outcome.to_dict()
        assert payload["sealed"] is False and payload["proof"] == "local", marker


def test_cloud_execution_binding() -> None:
    private, entry = _key()
    registry = parse_registry({"keys": [entry]})
    cloud = "0d9c1d7e-5b8a-4f7e-9a51-3f1c2b7d9e10"
    report = {"cloud_execution_id": cloud, "execute_receipt": _sealed_receipt(private, entry, execution_id=cloud)}
    assert run_is_sealed(report, run_id=RUN, execution_outcome="VERIFIED", registry=registry)
    # A Seal for some other Cloud execution does not seal this run.
    other = dict(report, cloud_execution_id="another-execution")
    assert not run_is_sealed(other, run_id=RUN, execution_outcome="VERIFIED", registry=registry)


def test_synthetic_target_marker_through_both_entry_points() -> None:
    from openadapt_agent.seal import explain_receipt_seal, verify_document

    private, entry = _key()
    registry = parse_registry({"keys": [entry]})
    absent = _sealed_receipt(private, entry)
    recognized = _sealed_receipt(private, entry, synthetic_target="execute-synthetic-target-v1")
    unknown = _sealed_receipt(private, entry, synthetic_target="production")
    altered = {**recognized, "synthetic_target": "execute-synthetic-target-v2"}

    assert explain_receipt_seal(absent, registry)[1] == "verified"
    assert explain_receipt_seal(recognized, registry)[1] == "verified"
    assert explain_receipt_seal(unknown, registry) == (None, "malformed_marker")
    assert explain_receipt_seal(altered, registry) == (None, "receipt_mismatch")

    assert "synthetic_target" not in verify_document(absent, registry)
    assert verify_document(recognized, registry)["synthetic_target"] is True
    assert verify_document(unknown, registry)["reason"] == "malformed_marker"
    assert verify_document(altered, registry)["verified"] is False

    def sealed(receipt):
        return run_is_sealed({"execute_receipt": receipt}, run_id=RUN, execution_outcome="VERIFIED", registry=registry)

    assert sealed(absent)
    assert not sealed(recognized) and not sealed(unknown) and not sealed(altered)
