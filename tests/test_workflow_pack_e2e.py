"""End-to-end tests for Signed WorkflowPacks over Flow IR and WorkflowPackExecutor.

Covers:
1. Pack Signing, Flow IR Bundle Binding & Persistent PackWatermarkStore Security.
2. Vertical #1 (Synthetic Unsigned Draft Read + Confirmed Write) with
   WorkstationControlRuntime wiring and truthful COMPILED_CACHE receipts.
3. Vertical #2 (Accounts Payable Invoice Read + Confirmed Draft Update) using
   both fresh_get_separate_context and independent_api readback.
4. Explicit regression tests for ALL 7 P0 security/correctness fixes:
   - P0-1: Fresh-GET readback on HTTP 200 POST form submits 1 POST, never 2.
   - P0-2: Playwright-style TimeoutError(Exception) -> needs_reconciliation receipt.
   - P0-3: Profile-derived trust, guard, allowed_operations, and ui_automation=False.
   - P0-4: Pack A approval rejected on Pack B with identical pack_id & serial.
   - P0-5: Live control label "Sign and Submit Claim" blocked; "Save Invoice" succeeds.
   - P0-6: entity_id binding, fail-closed truncation, never mask needs_reconciliation
     as paused, and pre-guard pause never burns single-use approval nonce.
   - P0-7: Zero-vertical-leakage generality guard + runnable Quickstart flow.
"""

from __future__ import annotations

import base64
import hashlib
import html
import http.server
import re
import threading
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from openadapt.capability_runtime import (
    CapabilityRuntime,
    sign_capability_approval,
    verify_capability_receipt,
)
from openadapt.dispatch_journal import TerminalProof
from openadapt.workflow_pack import (
    DEFAULT_MAX_READ_CHARS,
    FlowOperationContract,
    PackWatermarkStore,
    ReadbackContract,
    SignedWorkflowPack,
    WorkflowPack,
    WorkflowPackVerificationError,
    compute_flow_bundle_sha256,
    compute_pack_sha256,
    compute_text_sha256,
    sign_workflow_pack,
    verify_workflow_pack,
)
from openadapt.workflow_pack_executor import (
    InMemorySurfaceDriver,
    SignedDeviceGrant,
    SurfaceDriverError,
    WorkflowPackExecutor,
    build_workflow_contract,
    build_workflow_intent,
    sign_device_grant,
)
from openadapt.workstation_control import WorkstationControlRuntime
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import (
    PROFILE_SIGNATURE_DOMAIN,
    BrandingPolicy,
    CapabilityFlags,
    ControlPlanePolicy,
    GuardPolicy,
    SignedWorkstationProfile,
    WorkstationMode,
    WorkstationProfile,
    canonical_json_bytes,
    generate_ed25519_keypair,
    reference_accounts_payable_profile,
    sign_workstation_profile,
)

_NOW = datetime(2026, 6, 15, 14, 0, 0, tzinfo=timezone.utc)
_ISSUED = (_NOW - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
_EXPIRES = (_NOW + timedelta(days=30)).isoformat().replace("+00:00", "Z")


def _make_signed_profile(
    *,
    profile_id: str,
    product_name: str,
    org_name: str,
    origin: str,
    allowed_path_prefixes: tuple[str, ...],
    pack_pub_keys: dict[str, str],
    allowed_operations: tuple[str, ...] = (),
    allowed_apps: tuple[str, ...] = ("chromium",),
    ui_automation: bool = True,
    revision: int = 1,
    priv_key: Any | None = None,
    pub_b64: str | None = None,
) -> tuple[SignedWorkstationProfile, dict[str, str]]:
    if priv_key is None or pub_b64 is None:
        priv_key, pub_b64 = generate_ed25519_keypair()
    _, endpoint_pub_b64 = generate_ed25519_keypair()
    profile = WorkstationProfile(
        profile_id=profile_id,
        revision=revision,
        issued_at=_ISSUED,
        expires_at=_EXPIRES,
        mode=WorkstationMode.WORKSTATION_RUNNER,
        branding=BrandingPolicy(
            product_name=product_name,
            organization_name=org_name,
        ),
        control_plane=ControlPlanePolicy(
            origin=origin,
            allow_loopback_dev=True,
            endpoint_key=endpoint_pub_b64,
            allowed_origins=(origin,),
        ),
        capabilities=CapabilityFlags(ui_automation=ui_automation),
        guard=GuardPolicy(
            require_unlocked_screen=True,
            pause_on_human_takeover=True,
            block_on_unresolved_reconciliation=True,
            allowed_path_prefixes=allowed_path_prefixes,
            allowed_apps=allowed_apps,
        ),
        trusted_pack_signing_keys=pack_pub_keys,
        allowed_operations=allowed_operations,
    )
    signed = sign_workstation_profile(profile, priv_key, key_id="profile-k1")
    return signed, {"profile-k1": pub_b64}


def _vertical_one_bundles() -> tuple[dict[str, Any], dict[str, Any]]:
    read_bundle = {
        "ir_version": "2",
        "workflows": {
            "read_schedule": {
                "steps": [
                    {
                        "id": "nav_schedule",
                        "action": "navigate",
                        "path": "/workspace/schedule",
                    },
                    {
                        "id": "check_origin",
                        "action": "assert_origin",
                        "expected": "https://portal.example.test",
                    },
                    {
                        "id": "check_operator",
                        "action": "assert_text",
                        "selector": "#signed-in-user",
                        "expected_param": "expected_operator",
                    },
                    {
                        "id": "read_rows",
                        "action": "read_fields",
                        "selectors": {
                            "slot_1": "#row-1-summary",
                            "slot_2": "#row-2-summary",
                        },
                        "max_chars": 512,
                    },
                ]
            }
        },
    }
    write_bundle = {
        "ir_version": "2",
        "workflows": {
            "replace_unsigned_draft": {
                "steps": [
                    {
                        "id": "nav_record",
                        "action": "navigate",
                        "path_param": "record_path",
                    },
                    {
                        "id": "fill_draft",
                        "action": "fill",
                        "selector": "#draft-body",
                        "value_param": "confirmed_text",
                    },
                    {
                        "id": "click_save",
                        "action": "click",
                        "selector": "#btn-save-draft",
                    },
                ]
            }
        },
    }
    return read_bundle, write_bundle


def _make_vertical_one_pack(
    *,
    serial: int = 1,
    issued_at: str = _ISSUED,
    expires_at: str = _EXPIRES,
    safe_action_labels: tuple[str, ...] = ("Save Draft",),
    readback_max_chars: int = DEFAULT_MAX_READ_CHARS,
    metadata: dict[str, str] | None = None,
) -> tuple[WorkflowPack, dict[str, dict[str, Any]]]:
    read_bundle, write_bundle = _vertical_one_bundles()
    read_sha = compute_flow_bundle_sha256(read_bundle)
    write_sha = compute_flow_bundle_sha256(write_bundle)

    read_op = FlowOperationContract(
        operation_name="schedule.read",
        action_kind="read_only",
        flow_bundle_sha256=read_sha,
        entry_workflow_id="read_schedule",
        allowed_origins=("https://portal.example.test",),
        allowed_path_prefixes=("/workspace/schedule",),
        allowed_apps=("chromium",),
    )
    write_op = FlowOperationContract(
        operation_name="draft.replace_unsigned",
        action_kind="mutation",
        flow_bundle_sha256=write_sha,
        entry_workflow_id="replace_unsigned_draft",
        allowed_origins=("https://portal.example.test",),
        allowed_path_prefixes=("/workspace/records",),
        allowed_apps=("chromium",),
        identity_selector="#record-banner",
        prior_digest_selector="#draft-body",
        prior_state_selector="#record-status",
        expected_prior_state="unsigned",
        forbidden_prior_state="signed",
        first_mutation_step_id="fill_draft",
        safe_action_labels=safe_action_labels,
        readback=ReadbackContract(
            mode="fresh_get_separate_context",
            readback_path="{record_path}",
            target_selector="#draft-body",
            expected_value_param="confirmed_text",
            expected_state_selector="#record-status",
            expected_state_literal="unsigned",
            forbidden_state_literal="signed",
            max_chars=readback_max_chars,
        ),
    )
    pack = WorkflowPack(
        pack_id="records.unsigned-draft",
        serial=serial,
        issued_at=issued_at,
        expires_at=expires_at,
        operations=(read_op, write_op),
        metadata=metadata
        if metadata is not None
        else {"vertical": "synthetic-records"},
    )
    return pack, {read_sha: read_bundle, write_sha: write_bundle}


def _make_ap_invoice_pack(
    *,
    readback_mode: str = "fresh_get_separate_context",
    safe_action_labels: tuple[str, ...] = ("Save Invoice",),
) -> tuple[WorkflowPack, dict[str, dict[str, Any]]]:
    read_bundle = {
        "ir_version": "2",
        "workflows": {
            "read_invoice": {
                "steps": [
                    {
                        "id": "nav_inv",
                        "action": "navigate",
                        "path_param": "invoice_path",
                    },
                    {
                        "id": "check_ap_origin",
                        "action": "assert_origin",
                        "expected": "https://ap.ledger.test",
                    },
                    {
                        "id": "check_clerk",
                        "action": "assert_text",
                        "selector": "#ap-user",
                        "expected_param": "expected_clerk",
                    },
                    {
                        "id": "read_inv_fields",
                        "action": "read_fields",
                        "selectors": {
                            "vendor": "#vendor-name",
                            "amount": "#invoice-amount",
                            "state": "#invoice-state",
                        },
                    },
                ]
            }
        },
    }
    update_bundle = {
        "ir_version": "2",
        "workflows": {
            "update_invoice_draft": {
                "steps": [
                    {
                        "id": "nav_inv",
                        "action": "navigate",
                        "path_param": "invoice_path",
                    },
                    {
                        "id": "fill_memo",
                        "action": "fill",
                        "selector": "#gl-memo",
                        "value_param": "confirmed_memo",
                    },
                    {
                        "id": "save_inv_draft",
                        "action": "click",
                        "selector": "#btn-save-invoice-draft",
                    },
                ]
            }
        },
    }
    read_sha = compute_flow_bundle_sha256(read_bundle)
    update_sha = compute_flow_bundle_sha256(update_bundle)

    readback = (
        ReadbackContract(mode="independent_api")
        if readback_mode == "independent_api"
        else ReadbackContract(
            mode="fresh_get_separate_context",
            readback_path="{invoice_path}",
            target_selector="#gl-memo",
            expected_value_param="confirmed_memo",
            expected_state_selector="#invoice-state",
            expected_state_literal="pending_review",
            forbidden_state_literal="released",
        )
    )

    pack = WorkflowPack(
        pack_id="ap.invoice-drafts",
        serial=1,
        issued_at=_ISSUED,
        expires_at=_EXPIRES,
        operations=(
            FlowOperationContract(
                operation_name="invoice.read",
                action_kind="read_only",
                flow_bundle_sha256=read_sha,
                entry_workflow_id="read_invoice",
                allowed_origins=("https://ap.ledger.test",),
                allowed_path_prefixes=("/ap/invoices",),
                allowed_apps=("chromium",),
            ),
            FlowOperationContract(
                operation_name="invoice.update_draft",
                action_kind="mutation",
                flow_bundle_sha256=update_sha,
                entry_workflow_id="update_invoice_draft",
                allowed_origins=("https://ap.ledger.test",),
                allowed_path_prefixes=("/ap/invoices",),
                allowed_apps=("chromium",),
                identity_selector="#invoice-id",
                prior_digest_selector="#gl-memo",
                prior_state_selector="#invoice-state",
                expected_prior_state="pending_review",
                forbidden_prior_state="released",
                first_mutation_step_id="fill_memo",
                safe_action_labels=safe_action_labels,
                readback=readback,
            ),
        ),
        metadata={"vertical": "accounts-payable"},
    )
    return pack, {read_sha: read_bundle, update_sha: update_bundle}


_TEST_GRANT_PRIV, _TEST_GRANT_PUB = generate_ed25519_keypair()


def _sign_grant_for_op(
    *,
    pack: WorkflowPack,
    operation_name: str,
    tenant_id: str,
    entity_id: str,
    request_id: str,
    params: dict[str, Any],
    grant_priv: Any = _TEST_GRANT_PRIV,
    key_id: str = "grant-k1",
) -> SignedDeviceGrant:
    op = pack.get_operation(operation_name)
    assert op is not None
    intent = build_workflow_intent(
        tenant_id=tenant_id,
        entity_id=entity_id,
        pack_id=pack.pack_id,
        pack_serial=pack.serial,
        pack_sha256=compute_pack_sha256(pack),
        flow_bundle_sha256=op.flow_bundle_sha256,
        operation_name=operation_name,
        request_id=request_id,
        params=params,
    )
    return sign_device_grant(
        grant_priv,
        grant_id=f"grant-{request_id}",
        device_id="workstation-e2e-01",
        tenant_id=tenant_id,
        session_id="sess-e2e",
        operation_id=request_id,
        intent_sha256=hashlib.sha256(canonical_json_bytes(intent)).hexdigest(),
        key_id=key_id,
        now=_NOW,
    )


def _sign_approval_for_op(
    *,
    approval_priv: Any,
    pack: WorkflowPack,
    operation_name: str,
    tenant_id: str,
    entity_id: str,
    request_id: str,
    params: dict[str, Any],
    principal_id: str = "reviewer.alice",
) -> dict[str, Any]:
    op = pack.get_operation(operation_name)
    assert op is not None
    contract = build_workflow_contract(pack, op)
    intent = build_workflow_intent(
        tenant_id=tenant_id,
        entity_id=entity_id,
        pack_id=pack.pack_id,
        pack_serial=pack.serial,
        pack_sha256=compute_pack_sha256(pack),
        flow_bundle_sha256=op.flow_bundle_sha256,
        operation_name=operation_name,
        request_id=request_id,
        params=params,
    )
    return sign_capability_approval(
        signing_key=approval_priv,
        contract=contract,
        entity_id=entity_id,
        intent=intent,
        principal_id=principal_id,
    )


def _build_executor(
    tmp_path: Path,
    *,
    signed_profile: SignedWorkstationProfile,
    profile_keys: dict[str, str],
    driver: Any,
    flow_bundles: dict[str, dict[str, Any]],
    runtime: CapabilityRuntime | None = None,
    guard: WorkstationGuard | None = None,
    watermark_store: PackWatermarkStore | None = None,
    control_runtime: WorkstationControlRuntime | None = None,
    independent_api_readback: Any | None = None,
    screen_lock_probe: Any | None = None,
) -> tuple[WorkflowPackExecutor, CapabilityRuntime, WorkstationGuard]:
    rt = runtime or CapabilityRuntime(ledger_path=tmp_path / "ledger.jsonl")
    resolved_screen = screen_lock_probe or (lambda: False)
    resolved_guard = guard or WorkstationGuard(
        signed_profile.profile.guard,
        allowed_origins=signed_profile.profile.control_plane.allowed_origins,
        screen_lock_probe=resolved_screen,
    )
    executor = WorkflowPackExecutor(
        signed_profile=signed_profile,
        profile_trusted_keys=profile_keys,
        device_grant_trusted_keys={"grant-k1": _TEST_GRANT_PUB},
        capability_runtime=rt,
        driver=driver,
        guard=resolved_guard,
        flow_bundles=flow_bundles,
        watermark_store=watermark_store,
        control_runtime=control_runtime,
        independent_api_readback=independent_api_readback,
        screen_lock_probe=resolved_screen,
        dispatch_journal_path=tmp_path / "dispatch_journal.sqlite3",
        clock=lambda: _NOW,
    )
    return executor, rt, resolved_guard


# ---------------------------------------------------------------------------
# Test Group 1 — Pack Signing, Flow IR Binding & Persistent Watermarks
# ---------------------------------------------------------------------------


def test_pack_sign_verify_tamper_domain_expiry_and_watermarks(tmp_path: Path) -> None:
    pack, _ = _make_vertical_one_pack(serial=3)
    priv, pub_b64 = generate_ed25519_keypair()
    signed = sign_workflow_pack(pack, priv, "pack-k1")

    verified = verify_workflow_pack(
        signed, {"pack-k1": pub_b64}, min_serial=3, now=_NOW
    )
    assert verified == pack
    assert compute_pack_sha256(verified) == compute_pack_sha256(pack)

    tampered_signed = SignedWorkflowPack(
        pack=pack.model_copy(update={"serial": 4}),
        key_id=signed.key_id,
        signature_b64=signed.signature_b64,
    )
    with pytest.raises(WorkflowPackVerificationError) as exc_info:
        verify_workflow_pack(tampered_signed, {"pack-k1": pub_b64}, now=_NOW)
    assert exc_info.value.reason_code == "invalid_signature"

    wrong_domain_sig = priv.sign(
        PROFILE_SIGNATURE_DOMAIN + canonical_json_bytes(pack.model_dump(mode="json"))
    )
    forged = SignedWorkflowPack(
        pack=pack,
        key_id="pack-k1",
        signature_b64=base64.b64encode(wrong_domain_sig).decode("ascii"),
    )
    with pytest.raises(WorkflowPackVerificationError) as dom_exc:
        verify_workflow_pack(forged, {"pack-k1": pub_b64}, now=_NOW)
    assert dom_exc.value.reason_code == "invalid_signature"

    with pytest.raises(WorkflowPackVerificationError) as expired_exc:
        verify_workflow_pack(
            signed, {"pack-k1": pub_b64}, now=_NOW + timedelta(days=31)
        )
    assert expired_exc.value.reason_code == "pack_expired"

    # Persistent PackWatermarkStore survives restart and rejects downgrades.
    wm_path = tmp_path / "watermarks.sqlite3"
    with PackWatermarkStore(wm_path) as store1:
        assert store1.advance_pack_serial(pack.pack_id, 3) == 3
    with PackWatermarkStore(wm_path) as store2:
        assert store2.get_pack_min_serial(pack.pack_id) == 3
        with pytest.raises(WorkflowPackVerificationError) as wm_exc:
            store2.advance_pack_serial(pack.pack_id, 2)
        assert wm_exc.value.reason_code == "watermark_downgrade"


def test_flow_operation_contract_invariants() -> None:
    dummy_sha = "a" * 64
    with pytest.raises(ValidationError, match="identity_selector"):
        FlowOperationContract(
            operation_name="bad.mutation",
            action_kind="mutation",
            flow_bundle_sha256=dummy_sha,
            entry_workflow_id="w1",
            first_mutation_step_id="s1",
            readback=ReadbackContract(
                mode="fresh_get_separate_context", readback_path="/x"
            ),
        )

    with pytest.raises(ValidationError, match="ReadbackContract"):
        FlowOperationContract(
            operation_name="bad.no_readback",
            action_kind="mutation",
            flow_bundle_sha256=dummy_sha,
            entry_workflow_id="w1",
            identity_selector="#id",
            first_mutation_step_id="s1",
            readback=ReadbackContract(mode="none"),
        )

    with pytest.raises(ValidationError, match="read_only operation"):
        FlowOperationContract(
            operation_name="bad.readonly",
            action_kind="read_only",
            flow_bundle_sha256=dummy_sha,
            entry_workflow_id="w1",
            first_mutation_step_id="s1",
        )


# ---------------------------------------------------------------------------
# Test Group 2 — Vertical #1 (Synthetic Draft Record) + ControlRuntime
# ---------------------------------------------------------------------------


def test_vertical_one_read_write_replay_control_runtime_and_watermarks(
    tmp_path: Path,
) -> None:
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.one",
        product_name="Acme Runner",
        org_name="Acme Corp",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/schedule", "/workspace/records"),
        pack_pub_keys={"pack-k1": pack_pub},
        allowed_operations=("schedule.read", "draft.replace_unsigned"),
    )
    pack, bundles = _make_vertical_one_pack(serial=2)
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
    approval_priv, _ = generate_ed25519_keypair()

    prior_text = "Initial unsigned draft text."
    confirmed_text = "Updated confirmed unsigned draft text."
    driver = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/schedule",
        app="chromium",
        pages={
            "/workspace/schedule": {
                "#signed-in-user": "operator.alice",
                "#row-1-summary": "09:00 | Case-101 | Unsigned",
                "#row-2-summary": "10:00 | Case-102 | Unsigned",
            },
            "/workspace/records/rec-42": {
                "#record-banner": "Record rec-42",
                "#record-status": "unsigned",
                "#draft-body": prior_text,
            },
        },
        control_labels={"#btn-save-draft": "Save Draft"},
    )
    control_rt = WorkstationControlRuntime(
        profile_id="vertical.one", profile_revision=1
    )
    wm_store = PackWatermarkStore(tmp_path / "wm.sqlite3")
    executor, rt, _ = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        driver=driver,
        flow_bundles=bundles,
        watermark_store=wm_store,
        control_runtime=control_rt,
    )

    # 1. Bounded read succeeds
    ok_read = executor.execute_read(
        signed_pack, "schedule.read", {"expected_operator": "operator.alice"}
    )
    assert ok_read.status == "completed"
    assert ok_read.reads == {
        "slot_1": "09:00 | Case-101 | Unsigned",
        "slot_2": "10:00 | Case-102 | Unsigned",
    }

    # 2. Downgraded pack (serial=1 < watermark 2) rejected
    old_pack, _ = _make_vertical_one_pack(serial=1)
    old_signed = sign_workflow_pack(old_pack, pack_priv, "pack-k1")
    downgrade_res = executor.execute_read(
        old_signed, "schedule.read", {"expected_operator": "operator.alice"}
    )
    assert downgrade_res.status == "blocked"
    assert downgrade_res.reason_code == "pack_downgrade"

    # 3. Confirmed write succeeds with truthful COMPILED_CACHE receipt
    params = {
        "record_path": "/workspace/records/rec-42",
        "prior_state_sha256": compute_text_sha256(prior_text),
        "confirmed_text": confirmed_text,
    }
    approval = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-42",
        request_id="req-001",
        params=params,
    )
    grant_1 = _sign_grant_for_op(
        pack=pack,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-42",
        request_id="req-001",
        params=params,
    )
    res = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-42",
        request_id="req-001",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=grant_1,
    )
    assert res.status == "completed"
    assert res.verification_provenance == "fresh_get_separate_context"
    assert (
        driver.get_saved_field("#draft-body", path="/workspace/records/rec-42")
        == confirmed_text
    )
    assert driver.write_count == 1
    assert driver.save_count == 1
    assert driver.readback_count == 2  # target_selector + expected_state_selector
    assert res.receipt is not None
    assert res.receipt.actuator_kind == "compiled_cache"
    assert verify_capability_receipt(
        res.receipt, trusted_public_key=rt.signing_key.public_key()
    )
    assert control_rt.mutation_status("req-001") is None

    # 4. Replay rejected with 0 extra writes
    replay_res = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-42",
        request_id="req-001",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=grant_1,
    )
    assert replay_res.status == "blocked"
    assert replay_res.reason_code in (
        "approval_already_consumed",
        "duplicate_operation_id",
    )
    assert driver.write_count == 1

    # 5. Panic stop latched on control_runtime blocks new mutations immediately
    control_rt.handle_command("panic_stop", {})
    grant_2 = _sign_grant_for_op(
        pack=pack,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-42",
        request_id="req-002",
        params=params,
    )
    panic_res = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-42",
        request_id="req-002",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=grant_2,
    )
    assert panic_res.status == "blocked"
    assert panic_res.reason_code == "panic_stop_abort"
    wm_store.close()


# ---------------------------------------------------------------------------
# Test Group 3 — Vertical #2 (Accounts Payable Invoice, Unrelated Vertical)
# ---------------------------------------------------------------------------


def test_vertical_two_accounts_payable_fresh_get_and_independent_api(
    tmp_path: Path,
) -> None:
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.ap",
        product_name="LedgerFlow AP Runner",
        org_name="Acme Finance",
        origin="https://ap.ledger.test",
        allowed_path_prefixes=("/ap/invoices",),
        pack_pub_keys={"ap-k1": pack_pub},
        allowed_operations=("invoice.read", "invoice.update_draft"),
    )
    pack, bundles = _make_ap_invoice_pack(readback_mode="independent_api")
    signed_pack = sign_workflow_pack(pack, pack_priv, "ap-k1")
    approval_priv, _ = generate_ed25519_keypair()

    prior_memo = "GL-4000 pending"
    new_memo = "GL-4100 approved draft memo"
    driver = InMemorySurfaceDriver(
        origin="https://ap.ledger.test",
        path="/ap/invoices/INV-2026-09",
        app="chromium",
        pages={
            "/ap/invoices/INV-2026-09": {
                "#ap-user": "clerk.dana",
                "#invoice-id": "INV-2026-09",
                "#vendor-name": "Northwind Logistics",
                "#invoice-amount": "$4,250.00",
                "#invoice-state": "pending_review",
                "#gl-memo": prior_memo,
            }
        },
        control_labels={"#btn-save-invoice-draft": "Save Invoice"},
    )
    api_checks: list[str] = []

    def _api_verify(
        _op: FlowOperationContract, entity_id: str, params: dict[str, Any]
    ) -> bool:
        api_checks.append(entity_id)
        return (
            driver.get_saved_field("#gl-memo", path=params["invoice_path"])
            == params["confirmed_memo"]
        )

    executor, rt, _ = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        driver=driver,
        flow_bundles=bundles,
        independent_api_readback=_api_verify,
    )

    read_res = executor.execute_read(
        signed_pack,
        "invoice.read",
        {"invoice_path": "/ap/invoices/INV-2026-09", "expected_clerk": "clerk.dana"},
    )
    assert read_res.status == "completed"
    assert read_res.reads["vendor"] == "Northwind Logistics"

    params = {
        "invoice_path": "/ap/invoices/INV-2026-09",
        "prior_state_sha256": compute_text_sha256(prior_memo),
        "confirmed_memo": new_memo,
    }
    approval = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack,
        operation_name="invoice.update_draft",
        tenant_id="tenant-ap",
        entity_id="INV-2026-09",
        request_id="req-ap-1",
        params=params,
    )
    write_res = executor.execute_confirmed_write(
        signed_pack,
        "invoice.update_draft",
        tenant_id="tenant-ap",
        entity_id="INV-2026-09",
        request_id="req-ap-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=_sign_grant_for_op(
            pack=pack,
            operation_name="invoice.update_draft",
            tenant_id="tenant-ap",
            entity_id="INV-2026-09",
            request_id="req-ap-1",
            params=params,
        ),
    )
    assert write_res.status == "completed"
    assert write_res.verification_provenance == "independent_api"
    assert api_checks == ["INV-2026-09"]
    assert write_res.receipt is not None
    assert verify_capability_receipt(
        write_res.receipt, trusted_public_key=rt.signing_key.public_key()
    )


# ---------------------------------------------------------------------------
# P0-1 Regression: Fresh-GET readback on HTTP 200 POST form submits 1 POST, never 2
# ---------------------------------------------------------------------------


class _HttpFormSurfaceDriver:
    """Real HTTP SurfaceDriver talking to a local HTTP 200 POST form server."""

    def __init__(self, origin: str, path: str) -> None:
        self._origin = origin.rstrip("/")
        self._path = path
        self._html = ""
        self._pending_fields: dict[str, str] = {}
        self.navigate(path)

    def surface_kind(self) -> str:
        return "web"

    def current_origin(self) -> str:
        return self._origin

    def current_path(self) -> str:
        return self._path

    def current_app(self) -> str | None:
        return "chromium"

    def current_window_title(self) -> str | None:
        return "Local HTTP 200 Form"

    @staticmethod
    def _extract_by_id(doc: str, selector: str) -> str:
        elem_id = selector.lstrip("#")
        m = re.search(rf'id="{re.escape(elem_id)}"[^>]*>(.*?)</', doc, flags=re.DOTALL)
        if not m:
            raise SurfaceDriverError(
                f"selector not found: {selector}", reason_code="selector_not_found"
            )
        return html.unescape(m.group(1))

    def navigate(self, path: str) -> None:
        self._path = path
        with urllib.request.urlopen(f"{self._origin}{path}", timeout=5) as resp:
            self._html = resp.read().decode("utf-8")

    def read_text(
        self, selector: str, *, max_chars: int = DEFAULT_MAX_READ_CHARS
    ) -> str:
        raw = self._extract_by_id(self._html, selector)
        if len(raw) > max_chars:
            raise SurfaceDriverError("truncated", reason_code="field_truncated")
        return raw

    def read_control_label(self, selector: str, *, max_chars: int = 256) -> str:
        return self.read_text(selector, max_chars=max_chars).strip()

    def fill_text(self, selector: str, value: str) -> None:
        self._pending_fields[selector.lstrip("#")] = value

    def click(self, selector: str) -> None:
        _ = selector
        body = urllib.parse.urlencode(self._pending_fields).encode("utf-8")
        req = urllib.request.Request(
            f"{self._origin}{self._path}", data=body, method="POST"
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            self._html = resp.read().decode("utf-8")

    def readback_fresh_get(
        self,
        path: str,
        selector: str,
        *,
        max_chars: int = DEFAULT_MAX_READ_CHARS,
    ) -> str:
        # Separate fresh GET request — NEVER re-POSTs or reloads a POST response!
        with urllib.request.urlopen(f"{self._origin}{path}", timeout=5) as resp:
            fresh_html = resp.read().decode("utf-8")
        raw = self._extract_by_id(fresh_html, selector)
        if len(raw) > max_chars:
            raise SurfaceDriverError("truncated", reason_code="field_truncated")
        return raw


def test_p0_1_fresh_get_readback_http_200_post_submits_once_never_twice(
    tmp_path: Path,
) -> None:
    executor_src = (
        Path(__file__).resolve().parent.parent
        / "openadapt"
        / "workflow_pack_executor.py"
    ).read_text(encoding="utf-8")
    assert "page.reload(" not in executor_src
    assert ".first." not in executor_src

    state = {
        "draft_body": "Initial HTTP draft",
        "status": "unsigned",
        "posts": 0,
        "gets": 0,
    }

    class _Handler(http.server.BaseHTTPRequestHandler):
        def _render(self) -> bytes:
            page = (
                f"<html><body>"
                f'<div id="record-banner">Record rec-http-1</div>'
                f'<span id="record-status">{html.escape(state["status"])}</span>'
                f'<textarea id="draft-body">{html.escape(state["draft_body"])}</textarea>'
                f'<button id="btn-save-draft">Save Draft</button>'
                f"</body></html>"
            )
            return page.encode("utf-8")

        def do_GET(self) -> None:
            state["gets"] += 1
            payload = self._render()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self) -> None:
            state["posts"] += 1
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            form = urllib.parse.parse_qs(raw)
            if "draft-body" in form:
                state["draft_body"] = form["draft-body"][0]
            payload = self._render()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            _ = (format, args)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    origin = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        pack_priv, pack_pub = generate_ed25519_keypair()
        signed_profile, profile_keys = _make_signed_profile(
            profile_id="http.form",
            product_name="HTTP Runner",
            org_name="Acme",
            origin=origin,
            allowed_path_prefixes=("/workspace/records",),
            pack_pub_keys={"pack-k1": pack_pub},
            allowed_operations=("draft.replace_unsigned",),
        )
        _, write_bundle = _vertical_one_bundles()
        write_sha = compute_flow_bundle_sha256(write_bundle)
        op = FlowOperationContract(
            operation_name="draft.replace_unsigned",
            action_kind="mutation",
            flow_bundle_sha256=write_sha,
            entry_workflow_id="replace_unsigned_draft",
            allowed_origins=(origin,),
            allowed_path_prefixes=("/workspace/records",),
            allowed_apps=("chromium",),
            identity_selector="#record-banner",
            prior_digest_selector="#draft-body",
            prior_state_selector="#record-status",
            expected_prior_state="unsigned",
            forbidden_prior_state="signed",
            first_mutation_step_id="fill_draft",
            safe_action_labels=("Save Draft",),
            readback=ReadbackContract(
                mode="fresh_get_separate_context",
                readback_path="{record_path}",
                target_selector="#draft-body",
                expected_value_param="confirmed_text",
                expected_state_selector="#record-status",
                expected_state_literal="unsigned",
                forbidden_state_literal="signed",
            ),
        )
        pack = WorkflowPack(
            pack_id="records.http-form",
            serial=1,
            issued_at=_ISSUED,
            expires_at=_EXPIRES,
            operations=(op,),
        )
        signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
        approval_priv, _ = generate_ed25519_keypair()

        driver = _HttpFormSurfaceDriver(origin, "/workspace/records/rec-http-1")
        executor, _, _ = _build_executor(
            tmp_path,
            signed_profile=signed_profile,
            profile_keys=profile_keys,
            driver=driver,
            flow_bundles={write_sha: write_bundle},
        )
        params = {
            "record_path": "/workspace/records/rec-http-1",
            "prior_state_sha256": compute_text_sha256("Initial HTTP draft"),
            "confirmed_text": "Saved exactly once via POST",
        }
        approval = _sign_approval_for_op(
            approval_priv=approval_priv,
            pack=pack,
            operation_name="draft.replace_unsigned",
            tenant_id="tenant-http",
            entity_id="rec-http-1",
            request_id="req-http-1",
            params=params,
        )
        res = executor.execute_confirmed_write(
            signed_pack,
            "draft.replace_unsigned",
            tenant_id="tenant-http",
            entity_id="rec-http-1",
            request_id="req-http-1",
            params=params,
            approval_envelope=approval,
            approval_trusted_key=approval_priv.public_key(),
            device_grant=_sign_grant_for_op(
                pack=pack,
                operation_name="draft.replace_unsigned",
                tenant_id="tenant-http",
                entity_id="rec-http-1",
                request_id="req-http-1",
                params=params,
            ),
        )
        assert res.status == "completed"
        assert state["posts"] == 1
        assert state["gets"] >= 3  # initial + navigate + fresh-GET readback
        assert state["draft_body"] == "Saved exactly once via POST"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# P0-2 Regression: Playwright-style TimeoutError(Exception) -> needs_reconciliation
# ---------------------------------------------------------------------------


class _FakePlaywrightTimeoutError(Exception):
    """Mirrors playwright._impl._errors.TimeoutError (inherits from Exception, not TimeoutError)."""


def test_p0_2_playwright_timeout_error_becomes_needs_reconciliation_receipt(
    tmp_path: Path,
) -> None:
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.timeout",
        product_name="Acme Runner",
        org_name="Acme",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/records",),
        pack_pub_keys={"pack-k1": pack_pub},
    )
    pack, bundles = _make_vertical_one_pack()
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
    approval_priv, _ = generate_ed25519_keypair()

    prior_text = "Before timeout"
    driver = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-to",
        app="chromium",
        pages={
            "/workspace/records/rec-to": {
                "#record-banner": "Record rec-to",
                "#record-status": "unsigned",
                "#draft-body": prior_text,
            }
        },
        control_labels={"#btn-save-draft": "Save Draft"},
        click_exception=_FakePlaywrightTimeoutError(
            "Locator.click: Timeout 10000ms exceeded"
        ),
    )
    executor, rt, _ = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        driver=driver,
        flow_bundles=bundles,
    )
    params = {
        "record_path": "/workspace/records/rec-to",
        "prior_state_sha256": compute_text_sha256(prior_text),
        "confirmed_text": "Attempted write",
    }
    approval = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-to",
        request_id="req-to-1",
        params=params,
    )
    res = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-to",
        request_id="req-to-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=_sign_grant_for_op(
            pack=pack,
            operation_name="draft.replace_unsigned",
            tenant_id="tenant-a",
            entity_id="rec-to",
            request_id="req-to-1",
            params=params,
        ),
    )
    assert res.status == "needs_reconciliation"
    assert res.receipt is not None
    assert verify_capability_receipt(
        res.receipt, trusted_public_key=rt.signing_key.public_key()
    )
    hold = rt.get_entity_hold("tenant-a", "rec-to")
    assert hold is not None
    assert hold["status"] == "needs_reconciliation"


# ---------------------------------------------------------------------------
# P0-3 Regression: Profile-derived trust, guard, allowed_operations, ui_automation
# ---------------------------------------------------------------------------


def test_p0_3_profile_enforces_keys_guard_allowed_operations_and_ui_automation(
    tmp_path: Path,
) -> None:
    pack_priv, pack_pub = generate_ed25519_keypair()
    rogue_priv, rogue_pub = generate_ed25519_keypair()

    # Profile restricts allowed_path_prefixes, allowed_apps, allowed_operations, and trusted keys.
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="strict.profile",
        product_name="Strict Runner",
        org_name="Acme",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/schedule",),
        allowed_apps=("chromium",),
        pack_pub_keys={"pack-k1": pack_pub},
        allowed_operations=("schedule.read",),
    )
    pack, bundles = _make_vertical_one_pack()
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
    rogue_pack = sign_workflow_pack(pack, rogue_priv, "rogue-k1")

    # Caller tries to pass an overly permissive guard and rogue pack_trusted_keys!
    permissive_guard = WorkstationGuard(
        GuardPolicy(
            require_unlocked_screen=False,
            allowed_path_prefixes=(),
            allowed_apps=(),
        ),
        allowed_origins=(),
    )

    # 1. Disallowed app blocked by profile's guard despite permissive caller guard
    wrong_app_driver = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/schedule",
        app="other-browser",
        pages={"/workspace/schedule": {"#signed-in-user": "alice"}},
    )
    rt = CapabilityRuntime(ledger_path=tmp_path / "ledger.jsonl")
    exec_rogue = WorkflowPackExecutor(
        signed_profile=signed_profile,
        profile_trusted_keys=profile_keys,
        pack_trusted_keys={"rogue-k1": rogue_pub, "pack-k1": pack_pub},
        device_grant_trusted_keys={"grant-k1": _TEST_GRANT_PUB},
        capability_runtime=rt,
        driver=wrong_app_driver,
        guard=permissive_guard,
        flow_bundles=bundles,
        screen_lock_probe=lambda: False,
        dispatch_journal_path=tmp_path / "rogue_journal.sqlite3",
        clock=lambda: _NOW,
    )
    app_res = exec_rogue.execute_read(
        signed_pack, "schedule.read", {"expected_operator": "alice"}
    )
    assert app_res.status == "blocked"
    assert app_res.reason_code == "app_not_allowed"

    # 2. Rogue pack key rejected even though caller passed it in pack_trusted_keys
    rogue_res = exec_rogue.execute_read(
        rogue_pack, "schedule.read", {"expected_operator": "alice"}
    )
    assert rogue_res.status == "blocked"
    assert rogue_res.reason_code == "unknown_signer_key"

    # 3. Disallowed operation rejected by profile.allowed_operations
    op_res = exec_rogue.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="t",
        entity_id="e",
        request_id="r",
        params={},
        approval_envelope=None,
        approval_trusted_key=None,
        device_grant=_sign_grant_for_op(
            pack=pack,
            operation_name="draft.replace_unsigned",
            tenant_id="t",
            entity_id="e",
            request_id="r",
            params={},
        ),
    )
    assert op_res.status == "blocked"
    assert op_res.reason_code == "operation_not_allowed_by_profile"

    # 4. ui_automation=False in profile blocks execution
    disabled_profile, disabled_keys = _make_signed_profile(
        profile_id="disabled.ui",
        product_name="Disabled Runner",
        org_name="Acme",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/schedule",),
        pack_pub_keys={"pack-k1": pack_pub},
        ui_automation=False,
    )
    exec_disabled, _, _ = _build_executor(
        tmp_path / "disabled",
        signed_profile=disabled_profile,
        profile_keys=disabled_keys,
        driver=wrong_app_driver,
        flow_bundles=bundles,
    )
    disabled_res = exec_disabled.execute_read(
        signed_pack, "schedule.read", {"expected_operator": "alice"}
    )
    assert disabled_res.status == "blocked"
    assert disabled_res.reason_code == "ui_automation_disabled_by_profile"


# ---------------------------------------------------------------------------
# P0-4 Regression: Pack A approval rejected on Pack B with same pack_id & serial
# ---------------------------------------------------------------------------


def test_p0_4_approval_for_pack_a_rejected_on_pack_b_same_serial(
    tmp_path: Path,
) -> None:
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.bind",
        product_name="Acme Runner",
        org_name="Acme",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/records",),
        pack_pub_keys={"pack-k1": pack_pub},
    )
    pack_a, bundles_a = _make_vertical_one_pack(serial=1, metadata={"variant": "A"})
    pack_b, bundles_b = _make_vertical_one_pack(serial=1, metadata={"variant": "B"})
    assert pack_a.pack_id == pack_b.pack_id
    assert pack_a.serial == pack_b.serial
    assert compute_pack_sha256(pack_a) != compute_pack_sha256(pack_b)

    signed_pack_b = sign_workflow_pack(pack_b, pack_priv, "pack-k1")
    approval_priv, _ = generate_ed25519_keypair()

    prior_text = "Prior"
    driver = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-ab",
        app="chromium",
        pages={
            "/workspace/records/rec-ab": {
                "#record-banner": "Record rec-ab",
                "#record-status": "unsigned",
                "#draft-body": prior_text,
            }
        },
        control_labels={"#btn-save-draft": "Save Draft"},
    )
    executor, _, _ = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        driver=driver,
        flow_bundles={**bundles_a, **bundles_b},
    )
    params = {
        "record_path": "/workspace/records/rec-ab",
        "prior_state_sha256": compute_text_sha256(prior_text),
        "confirmed_text": "New text",
    }
    approval_a = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack_a,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-ab",
        request_id="req-ab",
        params=params,
    )
    res_b = executor.execute_confirmed_write(
        signed_pack_b,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-ab",
        request_id="req-ab",
        params=params,
        approval_envelope=approval_a,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=_sign_grant_for_op(
            pack=pack_b,
            operation_name="draft.replace_unsigned",
            tenant_id="tenant-a",
            entity_id="rec-ab",
            request_id="req-ab",
            params=params,
        ),
    )
    assert res_b.status == "blocked"
    assert res_b.reason_code == "approval_intent_digest_mismatch"
    assert driver.write_count == 0
    assert driver.save_count == 0


# ---------------------------------------------------------------------------
# P0-5 Regression: Live UI control label verification
# ---------------------------------------------------------------------------


def test_p0_5_live_attestation_button_blocked_and_safe_invoice_label_succeeds(
    tmp_path: Path,
) -> None:
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.labels",
        product_name="Acme Runner",
        org_name="Acme",
        origin="https://ap.ledger.test",
        allowed_path_prefixes=("/ap/invoices",),
        pack_pub_keys={"pack-k1": pack_pub},
    )
    pack, bundles = _make_ap_invoice_pack(safe_action_labels=("Save Invoice",))
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
    approval_priv, _ = generate_ed25519_keypair()

    prior_memo = "Initial memo"
    driver = InMemorySurfaceDriver(
        origin="https://ap.ledger.test",
        path="/ap/invoices/INV-100",
        app="chromium",
        pages={
            "/ap/invoices/INV-100": {
                "#invoice-id": "INV-100",
                "#invoice-state": "pending_review",
                "#gl-memo": prior_memo,
            }
        },
        # Live button actually says "Sign and Submit Claim"!
        control_labels={"#btn-save-invoice-draft": "Sign and Submit Claim"},
    )
    executor, rt, _ = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        driver=driver,
        flow_bundles=bundles,
    )
    params = {
        "invoice_path": "/ap/invoices/INV-100",
        "prior_state_sha256": compute_text_sha256(prior_memo),
        "confirmed_memo": "Updated memo",
    }
    approval1 = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack,
        operation_name="invoice.update_draft",
        tenant_id="tenant-ap",
        entity_id="INV-100",
        request_id="req-lbl-1",
        params=params,
    )
    blocked_res = executor.execute_confirmed_write(
        signed_pack,
        "invoice.update_draft",
        tenant_id="tenant-ap",
        entity_id="INV-100",
        request_id="req-lbl-1",
        params=params,
        approval_envelope=approval1,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=_sign_grant_for_op(
            pack=pack,
            operation_name="invoice.update_draft",
            tenant_id="tenant-ap",
            entity_id="INV-100",
            request_id="req-lbl-1",
            params=params,
        ),
    )
    # Fill happened before click, so PolicyGate denial on click triggers needs_reconciliation
    # with 0 clicks on the attestation button!
    assert blocked_res.status in ("blocked", "needs_reconciliation")
    assert "policy_forbidden_action" in blocked_res.reason_code
    assert driver.save_count == 0

    # Clear hold and switch live button label to safe "Save Invoice" -> succeeds!
    if rt.get_entity_hold("tenant-ap", "INV-100") is not None:
        rt.reconcile_entity_hold(
            "tenant-ap", "INV-100", principal_id="ops.admin", reason="verified_no_click"
        )
    if executor._dispatch_journal is not None:
        active_hold = executor._dispatch_journal.get_active_hold("tenant-ap", "INV-100")
        if active_hold is not None:
            executor._dispatch_journal.reconcile_hold(
                active_hold.operation_id,
                actor_id="ops.admin",
                reason="verified_no_click",
                observed_post_state_sha256=active_hold.pre_state_sha256,
                terminal_proof=TerminalProof(
                    proof_kind="quiescence_verified_absence",
                    source_id="policy-gate-audit",
                    observed_at_iso="2026-06-15T12:05:00Z",
                    evidence_sha256=compute_text_sha256("verified_no_click"),
                    verified_by="ops.admin",
                ),
            )
    driver.set_field("#gl-memo", prior_memo, path="/ap/invoices/INV-100", saved=True)
    driver.set_control_label("#btn-save-invoice-draft", "Save Invoice")
    approval2 = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack,
        operation_name="invoice.update_draft",
        tenant_id="tenant-ap",
        entity_id="INV-100",
        request_id="req-lbl-2",
        params=params,
    )
    ok_res = executor.execute_confirmed_write(
        signed_pack,
        "invoice.update_draft",
        tenant_id="tenant-ap",
        entity_id="INV-100",
        request_id="req-lbl-2",
        params=params,
        approval_envelope=approval2,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=_sign_grant_for_op(
            pack=pack,
            operation_name="invoice.update_draft",
            tenant_id="tenant-ap",
            entity_id="INV-100",
            request_id="req-lbl-2",
            params=params,
        ),
    )
    assert ok_res.status == "completed"
    assert driver.save_count == 1


# ---------------------------------------------------------------------------
# P0-6 Regression: entity_id mismatch, truncation, honest status, nonce preservation
# ---------------------------------------------------------------------------


def test_p0_6_identity_truncation_honest_status_and_nonce_preserved_on_pause(
    tmp_path: Path,
) -> None:
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.p06",
        product_name="Acme Runner",
        org_name="Acme",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/records",),
        pack_pub_keys={"pack-k1": pack_pub},
    )
    pack, bundles = _make_vertical_one_pack(readback_max_chars=20)
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
    approval_priv, _ = generate_ed25519_keypair()

    # 1. Missing/mismatched entity_id on screen stops before mutation (0 writes)
    driver_wrong_id = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-A",
        app="chromium",
        pages={
            "/workspace/records/rec-A": {
                "#record-banner": "Record rec-OTHER",
                "#record-status": "unsigned",
                "#draft-body": "short",
            }
        },
        control_labels={"#btn-save-draft": "Save Draft"},
    )
    exec1, _, _ = _build_executor(
        tmp_path / "id",
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        driver=driver_wrong_id,
        flow_bundles=bundles,
    )
    params_id = {
        "record_path": "/workspace/records/rec-A",
        "prior_state_sha256": compute_text_sha256("short"),
        "confirmed_text": "ok",
    }
    appr_id = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-A",
        request_id="req-id",
        params=params_id,
    )
    id_res = exec1.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-A",
        request_id="req-id",
        params=params_id,
        approval_envelope=appr_id,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=_sign_grant_for_op(
            pack=pack,
            operation_name="draft.replace_unsigned",
            tenant_id="tenant-a",
            entity_id="rec-A",
            request_id="req-id",
            params=params_id,
        ),
    )
    assert id_res.status == "blocked"
    assert id_res.reason_code == "identity_mismatch"
    assert driver_wrong_id.write_count == 0

    # 2. Truncated field (len > max_chars=20) fails closed
    long_text = "x" * 25
    driver_trunc = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-T",
        app="chromium",
        pages={
            "/workspace/records/rec-T": {
                "#record-banner": "Record rec-T",
                "#record-status": "unsigned",
                "#draft-body": long_text,
            }
        },
        control_labels={"#btn-save-draft": "Save Draft"},
    )
    exec2, _, _ = _build_executor(
        tmp_path / "trunc",
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        driver=driver_trunc,
        flow_bundles=bundles,
    )
    params_t = {
        "record_path": "/workspace/records/rec-T",
        "prior_state_sha256": compute_text_sha256(long_text),
        "confirmed_text": "short",
    }
    appr_t = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-T",
        request_id="req-t",
        params=params_t,
    )
    trunc_res = exec2.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-T",
        request_id="req-t",
        params=params_t,
        approval_envelope=appr_t,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=_sign_grant_for_op(
            pack=pack,
            operation_name="draft.replace_unsigned",
            tenant_id="tenant-a",
            entity_id="rec-T",
            request_id="req-t",
            params=params_t,
        ),
    )
    assert trunc_res.status == "blocked"
    assert driver_trunc.write_count == 0

    # 3. Pre-guard pause (screen locked) does NOT burn single-use approval nonce!
    screen_locked = {"value": True}
    driver_pause = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-P",
        app="chromium",
        pages={
            "/workspace/records/rec-P": {
                "#record-banner": "Record rec-P",
                "#record-status": "unsigned",
                "#draft-body": "old",
            }
        },
        control_labels={"#btn-save-draft": "Save Draft"},
    )
    exec3, _, _ = _build_executor(
        tmp_path / "pause",
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        driver=driver_pause,
        flow_bundles=bundles,
        screen_lock_probe=lambda: screen_locked["value"],
    )
    params_p = {
        "record_path": "/workspace/records/rec-P",
        "prior_state_sha256": compute_text_sha256("old"),
        "confirmed_text": "new",
    }
    appr_p = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-P",
        request_id="req-p",
        params=params_p,
    )
    grant_p = _sign_grant_for_op(
        pack=pack,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-P",
        request_id="req-p",
        params=params_p,
    )
    paused_res = exec3.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-P",
        request_id="req-p",
        params=params_p,
        approval_envelope=appr_p,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=grant_p,
    )
    assert paused_res.status == "paused"
    assert paused_res.reason_code == "screen_locked"
    assert driver_pause.write_count == 0

    # Unlock screen -> exact same approval succeeds (nonce was NOT burned)!
    screen_locked["value"] = False
    resumed_res = exec3.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-P",
        request_id="req-p",
        params=params_p,
        approval_envelope=appr_p,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=grant_p,
    )
    assert resumed_res.status == "completed"
    assert driver_pause.save_count == 1

    # 4. Mid-mutation takeover AFTER fill dispatched -> NEVER masked as paused!
    driver_mid = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-M",
        app="chromium",
        pages={
            "/workspace/records/rec-M": {
                "#record-banner": "Record rec-M",
                "#record-status": "unsigned",
                "#draft-body": "old",
            }
        },
        control_labels={"#btn-save-draft": "Save Draft"},
    )
    exec4, rt4, guard4 = _build_executor(
        tmp_path / "mid",
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        driver=driver_mid,
        flow_bundles=bundles,
    )

    def _trigger_takeover_after_fill(action: str, _target: str) -> None:
        if action == "fill_text":
            guard4.mark_human_takeover()

    driver_mid.on_step_hook = _trigger_takeover_after_fill
    params_m = {
        "record_path": "/workspace/records/rec-M",
        "prior_state_sha256": compute_text_sha256("old"),
        "confirmed_text": "mid-write",
    }
    appr_m = _sign_approval_for_op(
        approval_priv=approval_priv,
        pack=pack,
        operation_name="draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-M",
        request_id="req-m",
        params=params_m,
    )
    mid_res = exec4.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-M",
        request_id="req-m",
        params=params_m,
        approval_envelope=appr_m,
        approval_trusted_key=approval_priv.public_key(),
        device_grant=_sign_grant_for_op(
            pack=pack,
            operation_name="draft.replace_unsigned",
            tenant_id="tenant-a",
            entity_id="rec-M",
            request_id="req-m",
            params=params_m,
        ),
    )
    assert mid_res.status == "needs_reconciliation"
    assert rt4.get_entity_hold("tenant-a", "rec-M") is not None


# ---------------------------------------------------------------------------
# P0-7 Regression: Generality Guard + Runnable Quickstart Verification
# ---------------------------------------------------------------------------


def test_p0_7_zero_vertical_leakage_and_quickstart_flow(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    forbidden_terms = (
        "clearfills",
        "drchrono",
        "soap note",
        "soap_note",
        "patient_id",
        "encounter_id",
        "clinician",
        "hipaa",
        "ehr",
    )
    for rel in ("openadapt/workflow_pack.py", "openadapt/workflow_pack_executor.py"):
        content = (repo_root / rel).read_text(encoding="utf-8").lower()
        for term in forbidden_terms:
            assert term not in content, f"Vertical term {term!r} leaked into {rel}"

    # Runnable verification of the exact Quickstart flow from docs/signed-workflow-packs.md
    prof_key, prof_pub = generate_ed25519_keypair()
    pack_key, pack_pub = generate_ed25519_keypair()
    approval_key, _ = generate_ed25519_keypair()

    flow_bundle = {
        "ir_version": "2",
        "workflows": {
            "stage_invoice_draft": {
                "steps": [
                    {
                        "id": "fill_amount",
                        "action": "fill",
                        "selector": "#amount",
                        "value_param": "amount",
                    },
                    {"id": "save_btn", "action": "click", "selector": "#save"},
                ]
            }
        },
    }
    profile = reference_accounts_payable_profile(prof_pub).model_copy(
        update={
            "trusted_pack_signing_keys": {"pack-2026": pack_pub},
            "allowed_operations": ("invoice.stage_draft",),
        }
    )
    signed_profile = sign_workstation_profile(profile, prof_key, key_id="prof-1")
    op = FlowOperationContract(
        operation_name="invoice.stage_draft",
        action_kind="mutation",
        flow_bundle_sha256=compute_flow_bundle_sha256(flow_bundle),
        entry_workflow_id="stage_invoice_draft",
        allowed_origins=("https://erp.acme-finance.example",),
        identity_selector="#invoice-id",
        first_mutation_step_id="fill_amount",
        safe_action_labels=("Save Draft",),
        readback=ReadbackContract(
            mode="fresh_get_separate_context",
            readback_path="/ap/invoices/view",
            target_selector="#amount",
            expected_value_param="amount",
        ),
    )
    pack = WorkflowPack(
        pack_id="ap-invoice-pack",
        serial=1,
        issued_at="2026-01-01T00:00:00Z",
        expires_at="2027-01-01T00:00:00Z",
        operations=(op,),
    )
    signed_pack = sign_workflow_pack(pack, pack_key, key_id="pack-2026")
    runtime = CapabilityRuntime(ledger_path=tmp_path / "qs_ledger.jsonl")
    # Weekday 10:00 local time inside reference_accounts_payable_profile's work window (Mon-Fri 7..20)
    work_dt = datetime(2026, 6, 15, 10, 0, 0)
    guard = WorkstationGuard(
        profile.guard,
        allowed_origins=profile.control_plane.allowed_origins,
        screen_lock_probe=lambda: False,
        local_datetime_fn=lambda: work_dt,
    )
    driver = InMemorySurfaceDriver(
        origin="https://erp.acme-finance.example",
        path="/ap/invoices/view",
        app="chromium",
        pages={
            "/ap/invoices/view": {
                "#invoice-id": "INV-QS-1",
                "#amount": "100.00",
            }
        },
        control_labels={"#save": "Save Draft"},
    )
    executor = WorkflowPackExecutor(
        signed_profile=signed_profile,
        profile_trusted_keys={"prof-1": prof_pub},
        pack_trusted_keys=profile.trusted_pack_signing_keys,
        device_grant_trusted_keys={"grant-k1": _TEST_GRANT_PUB},
        capability_runtime=runtime,
        guard=guard,
        driver=driver,
        flow_bundles={op.flow_bundle_sha256: flow_bundle},
        dispatch_journal_path=tmp_path / "qs_journal.sqlite3",
        clock=lambda: _NOW,
    )
    params = {"amount": "250.00"}
    approval = _sign_approval_for_op(
        approval_priv=approval_key,
        pack=pack,
        operation_name="invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-QS-1",
        request_id="req-qs-1",
        params=params,
    )
    res = executor.execute_confirmed_write(
        signed_pack,
        "invoice.stage_draft",
        tenant_id="acme",
        entity_id="INV-QS-1",
        request_id="req-qs-1",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_key.public_key(),
        device_grant=_sign_grant_for_op(
            pack=pack,
            operation_name="invoice.stage_draft",
            tenant_id="acme",
            entity_id="INV-QS-1",
            request_id="req-qs-1",
            params=params,
        ),
    )
    assert res.status == "completed"
    assert driver.get_saved_field("#amount", path="/ap/invoices/view") == "250.00"
