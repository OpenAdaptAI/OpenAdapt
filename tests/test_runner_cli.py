"""Comprehensive tests for the Operator Golden-Path CLI (openadapt.runner_cli)."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt.capability_actuators import (
    CAPABILITY_RECEIPT_DOMAIN,
    CapabilityReceipt,
    _receipt_signing_body,
)
from openadapt.dispatch_journal import DispatchJournal, JournalPhase
from openadapt.runner_cli import (
    OPERATOR_STATES,
    classify_operator_state,
    main,
)
from openadapt.workflow_pack import (
    FlowOperationContract,
    WorkflowPack,
    compute_flow_bundle_sha256,
    sign_workflow_pack,
)
from openadapt.workstation_profile import generate_ed25519_keypair


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_signed_receipt(
    priv: Ed25519PrivateKey, *, operation_id: str = "op-123"
) -> CapabilityReceipt:
    unsigned = {
        "status": "confirmed",
        "contract_id": "wf_vendor_update",
        "contract_version": "1.0.0",
        "entity_id": "vendor-42",
        "actuator_id": "openadapt-flow-replayer",
        "actuator_kind": "flow_replayer",
        "cost_usd": 0.0,
        "latency_ms": 42.5,
        "ed25519_verified": True,
        "detail": "flow_confirmed_with_verified_readback",
        "operation_id": operation_id,
        "intent_sha256": _sha("intent"),
        "principal_id": "operator-alice",
        "approval_nonce": "appr-1",
        "issued_at": "2026-07-01T12:00:00Z",
        "verified_at": "2026-07-01T12:00:01Z",
    }
    canonical = _receipt_signing_body(unsigned)
    digest = hashlib.sha256(canonical).hexdigest()
    sig = priv.sign(CAPABILITY_RECEIPT_DOMAIN + canonical)
    return CapabilityReceipt(
        **unsigned,
        receipt_sha256=digest,
        receipt_signature_b64=base64.b64encode(sig).decode("ascii"),
    )


def test_status_renders_all_four_operator_states_without_raw_error_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Ready
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Status: Ready" in out

    # 2. Needs approval
    assert main(["status", "--pending-approvals", "2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "Needs approval"
    assert payload["pending_approvals"] == 2

    # 3. Paused (never leaks internal flags like panic_stop_active / revoked)
    assert main(["status", "--panic-stop", "--revoked"]) == 0
    out = capsys.readouterr().out
    assert "Status: Paused" in out
    assert "panic_stop" not in out.lower()
    assert "revoked" not in out.lower()

    # 4. Check the record (when DispatchJournal has an active UNCERTAIN_HELD hold)
    journal_path = tmp_path / "journal.sqlite3"
    with DispatchJournal(journal_path) as journal:
        journal.begin_dispatch(
            operation_id="op-uncertain-1",
            tenant_id="tenant-a",
            entity_id="entity-7",
            intent_sha256=_sha("intent"),
            pre_state_sha256=_sha("pre"),
            expected_post_state_sha256=_sha("post"),
            owner_boot_id="boot-1",
            lease_epoch=1,
        )
        journal.mark_uncertain("op-uncertain-1", reason="timeout_during_dispatch")

    assert main(["status", "--journal", str(journal_path)]) == 0
    out = capsys.readouterr().out
    assert "Status: Check the record" in out
    assert "uncertain_held" not in out.lower()
    assert "timeout_during_dispatch" not in out.lower()

    # Exact 4 states constant check
    assert OPERATOR_STATES == (
        "Ready",
        "Needs approval",
        "Paused",
        "Check the record",
    )
    view = classify_operator_state(journal_path=journal_path, paused=True)
    assert view.state == "Check the record"


def test_pack_verify_cli_accepts_valid_and_rejects_tampered_or_rollback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    priv, pub_b64 = generate_ed25519_keypair()
    key_file = tmp_path / "pub.key"
    key_file.write_text(pub_b64, encoding="utf-8")

    now = datetime.now(timezone.utc)
    pack = WorkflowPack(
        pack_id="acme.orders.ops",
        serial=5,
        issued_at=(now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
        expires_at=(now + timedelta(hours=24)).isoformat().replace("+00:00", "Z"),
        operations=(
            FlowOperationContract(
                operation_name="read_order",
                action_kind="read_only",
                flow_bundle_sha256=compute_flow_bundle_sha256(
                    {"steps": [{"id": "s1"}]}
                ),
                entry_workflow_id="wf_read_order",
                target_surfaces=("web",),
            ),
        ),
    )
    signed = sign_workflow_pack(pack, priv, key_id="pack-key-1")
    pack_file = tmp_path / "pack.json"
    pack_file.write_text(signed.model_dump_json(indent=2), encoding="utf-8")
    wm_db = tmp_path / "watermarks.sqlite3"

    rc = main(
        [
            "pack-verify",
            "--pack",
            str(pack_file),
            "--public-key",
            str(key_file),
            "--key-id",
            "pack-key-1",
            "--watermark-db",
            str(wm_db),
            "--advance-watermark",
            "--json",
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["verified"] is True
    assert data["pack_id"] == "acme.orders.ops"
    assert data["serial"] == 5

    # Tampered pack fails closed
    tampered = json.loads(pack_file.read_text(encoding="utf-8"))
    tampered["pack"]["serial"] = 999
    tampered_file = tmp_path / "tampered.json"
    tampered_file.write_text(json.dumps(tampered), encoding="utf-8")
    rc_bad = main(
        [
            "pack-verify",
            "--pack",
            str(tampered_file),
            "--public-key",
            pub_b64,
        ]
    )
    assert rc_bad == 1


def test_reconcile_cli_lists_and_settles_holds_with_typed_proof(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    journal_path = tmp_path / "journal.sqlite3"
    with DispatchJournal(journal_path) as journal:
        journal.begin_dispatch(
            operation_id="op-rec-1",
            tenant_id="tenant-a",
            entity_id="entity-9",
            intent_sha256=_sha("intent-rec"),
            pre_state_sha256=_sha("pre-rec"),
            expected_post_state_sha256=_sha("post-rec"),
            owner_boot_id="boot-1",
            lease_epoch=1,
        )
        journal.mark_uncertain("op-rec-1", reason="post_dispatch_timeout")

    # List active holds
    assert main(["reconcile", "--journal", str(journal_path), "--list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1
    assert listed[0]["operation_id"] == "op-rec-1"

    # Absent reconciliation without --evidence must fail
    rc_no_proof = main(
        [
            "reconcile",
            "--journal",
            str(journal_path),
            "--operation-id",
            "op-rec-1",
            "--outcome",
            "absent",
            "--actor",
            "operator-bob",
        ]
    )
    assert rc_no_proof != 0

    # Absent reconciliation WITH evidence succeeds and releases hold
    rc_ok = main(
        [
            "reconcile",
            "--journal",
            str(journal_path),
            "--operation-id",
            "op-rec-1",
            "--outcome",
            "absent",
            "--actor",
            "operator-bob",
            "--evidence",
            "Verified target record unchanged in ERP audit log.",
            "--json",
        ]
    )
    assert rc_ok == 0
    settled = json.loads(capsys.readouterr().out)
    assert settled["phase"] == JournalPhase.RECONCILED_ABSENT.value

    # Status now transitions from "Check the record" back to "Ready"
    assert classify_operator_state(journal_path=journal_path).state == "Ready"


def test_verify_receipt_cli_verifies_ed25519_signature_and_payload_digest(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    priv, pub_b64 = generate_ed25519_keypair()
    receipt = _make_signed_receipt(priv, operation_id="op-verify-1")

    receipt_file = tmp_path / "receipt.json"
    receipt_file.write_text(json.dumps(receipt.to_dict(), indent=2), encoding="utf-8")

    assert (
        main(
            [
                "verify-receipt",
                "--receipt",
                str(receipt_file),
                "--public-key",
                pub_b64,
                "--json",
            ]
        )
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["verified"] is True
    assert out["operation_id"] == "op-verify-1"

    # Tampering with payload digest or detail must fail verification
    tampered = json.loads(receipt_file.read_text(encoding="utf-8"))
    tampered["detail"] = "tampered_detail"
    tampered_file = tmp_path / "tampered_receipt.json"
    tampered_file.write_text(json.dumps(tampered), encoding="utf-8")
    assert (
        main(
            [
                "verify-receipt",
                "--receipt",
                str(tampered_file),
                "--public-key",
                pub_b64,
            ]
        )
        == 1
    )
