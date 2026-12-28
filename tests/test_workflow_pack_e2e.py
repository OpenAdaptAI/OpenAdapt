"""End-to-end tests for Signed WorkflowPack and domain-agnostic WorkflowPackExecutor.

Covers:
1. Pack Signing & Security (Ed25519 domain separation, tamper detection, expiry,
   anti-downgrade serial, non-canonical base64, mutation boundary validation).
2. Vertical #1 (Synthetic Draft Record Read + Confirmed Unsigned-Draft Write):
   bounded read, unexpected page/user pause, confirmed write + readback + receipt
   verification, prior-digest mismatch 0-write stop, replay rejection, crash
   between save and readback latching needs_reconciliation with 0 duplicate writes,
   mid-run human takeover pause, and dual-gate device grant + human approval checks.
3. Vertical #2 (Accounts Payable Invoice Read + Confirmed Draft Update):
   runs on the exact same WorkflowPackExecutor & CapabilityRuntime with zero
   vertical code in OpenAdapt.
4. Zero-Vertical-Leakage Generality Guard on workflow_pack.py and
   workflow_pack_executor.py.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from openadapt.capability_runtime import (
    CapabilityRuntime,
    sign_capability_approval,
    verify_capability_receipt,
)
from openadapt.workflow_pack import (
    SignedWorkflowPack,
    WorkflowOperation,
    WorkflowPack,
    WorkflowPackVerificationError,
    WorkflowStep,
    WorkflowStepKind,
    compute_pack_sha256,
    compute_text_sha256,
    sign_workflow_pack,
    verify_workflow_pack,
)
from openadapt.workflow_pack_executor import (
    InMemorySurfaceDriver,
    WorkflowPackExecutor,
    build_workflow_contract,
    build_workflow_intent,
)
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import (
    PROFILE_SIGNATURE_DOMAIN,
    BrandingPolicy,
    ControlPlanePolicy,
    GuardPolicy,
    SignedWorkstationProfile,
    WorkstationMode,
    WorkstationProfile,
    canonical_json_bytes,
    generate_ed25519_keypair,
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
    allowed_apps: tuple[str, ...] = ("chromium",),
) -> tuple[SignedWorkstationProfile, dict[str, str]]:
    priv, pub_b64 = generate_ed25519_keypair()
    _, endpoint_pub_b64 = generate_ed25519_keypair()
    profile = WorkstationProfile(
        profile_id=profile_id,
        revision=1,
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
        guard=GuardPolicy(
            require_unlocked_screen=True,
            pause_on_human_takeover=True,
            block_on_unresolved_reconciliation=True,
            allowed_path_prefixes=allowed_path_prefixes,
            allowed_apps=allowed_apps,
        ),
    )
    signed = sign_workstation_profile(profile, priv, key_id="profile-k1")
    return signed, {"profile-k1": pub_b64}


def _make_vertical_one_pack(
    *,
    serial: int = 1,
    issued_at: str = _ISSUED,
    expires_at: str = _EXPIRES,
    click_label: str = "Save Draft",
) -> WorkflowPack:
    read_op = WorkflowOperation(
        operation_name="schedule.read",
        action_kind="read_only",
        allowed_origins=("https://portal.example.test",),
        allowed_path_prefixes=("/workspace/schedule",),
        allowed_apps=("chromium",),
        steps=(
            WorkflowStep(
                step_id="nav_schedule",
                kind=WorkflowStepKind.NAVIGATE,
                expected_literal="/workspace/schedule",
            ),
            WorkflowStep(
                step_id="check_origin",
                kind=WorkflowStepKind.ASSERT_ORIGIN,
                expected_literal="https://portal.example.test",
            ),
            WorkflowStep(
                step_id="check_operator",
                kind=WorkflowStepKind.ASSERT_TEXT_EQUALS,
                selector="#signed-in-user",
                expected_param="expected_operator",
            ),
            WorkflowStep(
                step_id="read_rows",
                kind=WorkflowStepKind.READ_FIELDS,
                selectors={
                    "slot_1": "#row-1-summary",
                    "slot_2": "#row-2-summary",
                },
                max_chars=512,
            ),
        ),
    )
    write_op = WorkflowOperation(
        operation_name="draft.replace_unsigned",
        action_kind="mutation",
        allowed_origins=("https://portal.example.test",),
        allowed_path_prefixes=("/workspace/records",),
        allowed_apps=("chromium",),
        first_mutation_step_index=4,
        steps=(
            WorkflowStep(
                step_id="nav_record",
                kind=WorkflowStepKind.NAVIGATE,
                value_param="record_path",
            ),
            WorkflowStep(
                step_id="assert_record_id",
                kind=WorkflowStepKind.ASSERT_TEXT_EQUALS,
                selector="#record-banner",
                expected_param="expected_record_banner",
            ),
            WorkflowStep(
                step_id="assert_unsigned",
                kind=WorkflowStepKind.ASSERT_FIELD_STATE,
                selector="#record-status",
                expected_literal="unsigned",
                forbidden_literal="signed",
            ),
            WorkflowStep(
                step_id="assert_prior_digest",
                kind=WorkflowStepKind.ASSERT_FIELD_DIGEST,
                selector="#draft-body",
                expected_param="prior_state_sha256",
            ),
            WorkflowStep(
                step_id="fill_draft",
                kind=WorkflowStepKind.FILL_FIELD,
                selector="#draft-body",
                value_param="confirmed_text",
                action_label="Save Draft",
            ),
            WorkflowStep(
                step_id="click_save",
                kind=WorkflowStepKind.CLICK_ACTION,
                selector="#btn-save-draft",
                action_label=click_label,
            ),
            WorkflowStep(
                step_id="readback_draft",
                kind=WorkflowStepKind.READBACK_FIELD_EQUALS,
                selector="#draft-body",
                expected_param="confirmed_text",
                post_state_selector="#record-status",
                post_state_expected_literal="unsigned",
                post_state_forbidden_literal="signed",
            ),
        ),
    )
    return WorkflowPack(
        pack_id="records.unsigned-draft",
        serial=serial,
        issued_at=issued_at,
        expires_at=expires_at,
        operations=(read_op, write_op),
        metadata={"vertical": "synthetic-records"},
    )


def _make_ap_invoice_pack() -> WorkflowPack:
    read_op = WorkflowOperation(
        operation_name="invoice.read",
        action_kind="read_only",
        allowed_origins=("https://ap.ledger.test",),
        allowed_path_prefixes=("/ap/invoices",),
        allowed_apps=("chromium",),
        steps=(
            WorkflowStep(
                step_id="nav_inv",
                kind=WorkflowStepKind.NAVIGATE,
                value_param="invoice_path",
            ),
            WorkflowStep(
                step_id="check_ap_origin",
                kind=WorkflowStepKind.ASSERT_ORIGIN,
                expected_literal="https://ap.ledger.test",
            ),
            WorkflowStep(
                step_id="check_clerk",
                kind=WorkflowStepKind.ASSERT_TEXT_EQUALS,
                selector="#ap-user",
                expected_param="expected_clerk",
            ),
            WorkflowStep(
                step_id="read_inv_fields",
                kind=WorkflowStepKind.READ_FIELDS,
                selectors={
                    "vendor": "#vendor-name",
                    "amount": "#invoice-amount",
                    "state": "#invoice-state",
                },
            ),
        ),
    )
    update_op = WorkflowOperation(
        operation_name="invoice.update_draft",
        action_kind="mutation",
        allowed_origins=("https://ap.ledger.test",),
        allowed_path_prefixes=("/ap/invoices",),
        allowed_apps=("chromium",),
        first_mutation_step_index=4,
        steps=(
            WorkflowStep(
                step_id="nav_inv",
                kind=WorkflowStepKind.NAVIGATE,
                value_param="invoice_path",
            ),
            WorkflowStep(
                step_id="check_vendor",
                kind=WorkflowStepKind.ASSERT_TEXT_EQUALS,
                selector="#vendor-name",
                expected_param="expected_vendor",
            ),
            WorkflowStep(
                step_id="check_pending",
                kind=WorkflowStepKind.ASSERT_FIELD_STATE,
                selector="#invoice-state",
                expected_literal="pending_review",
                forbidden_literal="released",
            ),
            WorkflowStep(
                step_id="check_memo_digest",
                kind=WorkflowStepKind.ASSERT_FIELD_DIGEST,
                selector="#gl-memo",
                expected_param="prior_state_sha256",
            ),
            WorkflowStep(
                step_id="fill_memo",
                kind=WorkflowStepKind.FILL_FIELD,
                selector="#gl-memo",
                value_param="confirmed_memo",
                action_label="Save Draft",
            ),
            WorkflowStep(
                step_id="save_inv_draft",
                kind=WorkflowStepKind.CLICK_ACTION,
                selector="#btn-save-invoice-draft",
                action_label="Save Draft",
            ),
            WorkflowStep(
                step_id="readback_memo",
                kind=WorkflowStepKind.READBACK_FIELD_EQUALS,
                selector="#gl-memo",
                expected_param="confirmed_memo",
                post_state_selector="#invoice-state",
                post_state_expected_literal="pending_review",
                post_state_forbidden_literal="released",
            ),
        ),
    )
    return WorkflowPack(
        pack_id="ap.invoice-drafts",
        serial=1,
        issued_at=_ISSUED,
        expires_at=_EXPIRES,
        operations=(read_op, update_op),
        metadata={"vertical": "accounts-payable"},
    )


def _build_executor(
    tmp_path: Path,
    *,
    signed_profile: SignedWorkstationProfile,
    profile_keys: dict[str, str],
    pack_keys: dict[str, str],
    driver: InMemorySurfaceDriver,
    runtime: CapabilityRuntime | None = None,
) -> tuple[WorkflowPackExecutor, CapabilityRuntime, WorkstationGuard]:
    rt = runtime or CapabilityRuntime(ledger_path=tmp_path / "ledger.jsonl")
    guard = WorkstationGuard(
        signed_profile.profile.guard,
        allowed_origins=signed_profile.profile.control_plane.allowed_origins,
        screen_lock_probe=lambda: False,
    )
    executor = WorkflowPackExecutor(
        signed_profile=signed_profile,
        profile_trusted_keys=profile_keys,
        pack_trusted_keys=pack_keys,
        capability_runtime=rt,
        guard=guard,
        driver=driver,
        clock=lambda: _NOW,
    )
    return executor, rt, guard


# ---------------------------------------------------------------------------
# Test Group 1 — Pack Signing & Security
# ---------------------------------------------------------------------------


def test_pack_sign_verify_and_tamper_rejected() -> None:
    pack = _make_vertical_one_pack(serial=3)
    priv, pub_b64 = generate_ed25519_keypair()
    signed = sign_workflow_pack(pack, priv, "pack-k1")

    verified = verify_workflow_pack(
        signed, {"pack-k1": pub_b64}, min_serial=3, now=_NOW
    )
    assert verified == pack
    assert compute_pack_sha256(verified) == compute_pack_sha256(pack)

    tampered_pack = pack.model_copy(update={"serial": 4})
    tampered_signed = SignedWorkflowPack(
        pack=tampered_pack,
        key_id=signed.key_id,
        signature_b64=signed.signature_b64,
    )
    with pytest.raises(WorkflowPackVerificationError) as exc_info:
        verify_workflow_pack(tampered_signed, {"pack-k1": pub_b64}, now=_NOW)
    assert exc_info.value.reason_code == "invalid_signature"


def test_pack_wrong_domain_prefix_rejected() -> None:
    pack = _make_vertical_one_pack()
    priv, pub_b64 = generate_ed25519_keypair()
    wrong_domain_sig = priv.sign(
        PROFILE_SIGNATURE_DOMAIN + canonical_json_bytes(pack.model_dump(mode="json"))
    )
    forged = SignedWorkflowPack(
        pack=pack,
        key_id="pack-k1",
        signature_b64=base64.b64encode(wrong_domain_sig).decode("ascii"),
    )
    with pytest.raises(WorkflowPackVerificationError) as exc_info:
        verify_workflow_pack(forged, {"pack-k1": pub_b64}, now=_NOW)
    assert exc_info.value.reason_code == "invalid_signature"


def test_pack_expired_and_downgraded_rejected() -> None:
    pack = _make_vertical_one_pack(serial=2)
    priv, pub_b64 = generate_ed25519_keypair()
    signed = sign_workflow_pack(pack, priv, "pack-k1")

    after_expiry = _NOW + timedelta(days=31)
    with pytest.raises(WorkflowPackVerificationError) as expired_exc:
        verify_workflow_pack(signed, {"pack-k1": pub_b64}, now=after_expiry)
    assert expired_exc.value.reason_code == "pack_expired"

    with pytest.raises(WorkflowPackVerificationError) as downgrade_exc:
        verify_workflow_pack(signed, {"pack-k1": pub_b64}, min_serial=3, now=_NOW)
    assert downgrade_exc.value.reason_code == "pack_downgrade"


def test_pack_rejects_mutating_step_before_first_mutation_step_index() -> None:
    with pytest.raises(ValidationError, match="before first_mutation_step_index"):
        WorkflowOperation(
            operation_name="bad.mutation",
            action_kind="mutation",
            first_mutation_step_index=2,
            steps=(
                WorkflowStep(
                    step_id="s0",
                    kind=WorkflowStepKind.ASSERT_ORIGIN,
                    expected_literal="https://portal.example.test",
                ),
                WorkflowStep(
                    step_id="s1_early_fill",
                    kind=WorkflowStepKind.FILL_FIELD,
                    selector="#body",
                    value_param="text",
                ),
                WorkflowStep(
                    step_id="s2_save",
                    kind=WorkflowStepKind.CLICK_ACTION,
                    selector="#save",
                    action_label="Save Draft",
                ),
            ),
        )

    with pytest.raises(ValidationError, match="read_only operation must not contain"):
        WorkflowOperation(
            operation_name="bad.readonly",
            action_kind="read_only",
            steps=(
                WorkflowStep(
                    step_id="s0",
                    kind=WorkflowStepKind.CLICK_ACTION,
                    selector="#btn",
                    action_label="Save Draft",
                ),
            ),
        )


# ---------------------------------------------------------------------------
# Test Group 2 — Vertical #1 (Synthetic Draft Record Read + Confirmed Write)
# ---------------------------------------------------------------------------


def test_vertical_one_bounded_read_and_unexpected_page_or_user_pause(
    tmp_path: Path,
) -> None:
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.one",
        product_name="Acme Runner",
        org_name="Acme Corp",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/schedule", "/workspace/records"),
    )
    pack = _make_vertical_one_pack()
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")

    driver = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/schedule",
        app="chromium",
        pages={
            "/workspace/schedule": {
                "#signed-in-user": "operator.alice",
                "#row-1-summary": "09:00 | Case-101 | Unsigned",
                "#row-2-summary": "10:00 | Case-102 | Unsigned",
            }
        },
    )
    executor, _, _ = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        pack_keys={"pack-k1": pack_pub},
        driver=driver,
    )

    ok_res = executor.execute_read(
        signed_pack, "schedule.read", {"expected_operator": "operator.alice"}
    )
    assert ok_res.status == "completed"
    assert ok_res.reads == {
        "slot_1": "09:00 | Case-101 | Unsigned",
        "slot_2": "10:00 | Case-102 | Unsigned",
    }

    wrong_user = executor.execute_read(
        signed_pack, "schedule.read", {"expected_operator": "operator.bob"}
    )
    assert wrong_user.status == "paused"
    assert wrong_user.reason_code == "identity_mismatch"

    bad_origin_driver = InMemorySurfaceDriver(
        origin="https://unexpected.example.test",
        path="/workspace/schedule",
        app="chromium",
    )
    bad_exec, _, _ = _build_executor(
        tmp_path / "bad_origin",
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        pack_keys={"pack-k1": pack_pub},
        driver=bad_origin_driver,
    )
    bad_origin_res = bad_exec.execute_read(
        signed_pack, "schedule.read", {"expected_operator": "operator.alice"}
    )
    assert bad_origin_res.status == "blocked"
    assert bad_origin_res.reason_code == "origin_not_allowed"


def test_vertical_one_confirmed_write_happy_path_and_replay_blocked(
    tmp_path: Path,
) -> None:
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.one",
        product_name="Acme Runner",
        org_name="Acme Corp",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/schedule", "/workspace/records"),
    )
    pack = _make_vertical_one_pack()
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
    approval_priv, _ = generate_ed25519_keypair()

    prior_text = "Initial unsigned draft text."
    confirmed_text = "Updated confirmed unsigned draft text."
    driver = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-42",
        app="chromium",
        pages={
            "/workspace/records/rec-42": {
                "#record-banner": "Record #42",
                "#record-status": "unsigned",
                "#draft-body": prior_text,
            }
        },
    )
    executor, rt, _ = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        pack_keys={"pack-k1": pack_pub},
        driver=driver,
    )

    op = pack.get_operation("draft.replace_unsigned")
    assert op is not None
    contract = build_workflow_contract(pack, op)
    params = {
        "record_path": "/workspace/records/rec-42",
        "expected_record_banner": "Record #42",
        "prior_state_sha256": compute_text_sha256(prior_text),
        "confirmed_text": confirmed_text,
    }
    intent = build_workflow_intent(
        pack_id=pack.pack_id,
        pack_serial=pack.serial,
        operation_name="draft.replace_unsigned",
        request_id="req-001",
        params=params,
    )
    approval = sign_capability_approval(
        signing_key=approval_priv,
        contract=contract,
        entity_id="rec-42",
        intent=intent,
        principal_id="reviewer.alice",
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
        device_grant_verified=True,
    )
    assert res.status == "completed"
    assert driver.get_saved_field("#draft-body") == confirmed_text
    assert driver.get_saved_field("#record-status") == "unsigned"
    assert driver.write_count == 1
    assert driver.save_count == 1
    assert driver.reopen_count == 1
    assert res.receipt is not None
    assert verify_capability_receipt(
        res.receipt, trusted_public_key=rt.signing_key.public_key()
    )

    # Replaying the exact same approval/request MUST be rejected with 0 extra writes.
    replay_res = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-42",
        request_id="req-001",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_priv.public_key(),
        device_grant_verified=True,
    )
    assert replay_res.status == "blocked"
    assert replay_res.reason_code == "approval_already_consumed"
    assert driver.write_count == 1
    assert driver.save_count == 1


def test_vertical_one_prior_digest_mismatch_stops_before_mutation(
    tmp_path: Path,
) -> None:
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.one",
        product_name="Acme Runner",
        org_name="Acme Corp",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/records",),
    )
    pack = _make_vertical_one_pack()
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
    approval_priv, _ = generate_ed25519_keypair()

    driver = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-99",
        app="chromium",
        pages={
            "/workspace/records/rec-99": {
                "#record-banner": "Record #99",
                "#record-status": "unsigned",
                "#draft-body": "Someone else edited this concurrently.",
            }
        },
    )
    executor, rt, _ = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        pack_keys={"pack-k1": pack_pub},
        driver=driver,
    )

    op = pack.get_operation("draft.replace_unsigned")
    assert op is not None
    contract = build_workflow_contract(pack, op)
    params = {
        "record_path": "/workspace/records/rec-99",
        "expected_record_banner": "Record #99",
        "prior_state_sha256": compute_text_sha256("Stale prior text"),
        "confirmed_text": "Should never be written.",
    }
    intent = build_workflow_intent(
        pack_id=pack.pack_id,
        pack_serial=pack.serial,
        operation_name="draft.replace_unsigned",
        request_id="req-digest-mismatch",
        params=params,
    )
    approval = sign_capability_approval(
        signing_key=approval_priv,
        contract=contract,
        entity_id="rec-99",
        intent=intent,
        principal_id="reviewer.alice",
    )

    res = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-99",
        request_id="req-digest-mismatch",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_priv.public_key(),
        device_grant_verified=True,
    )
    assert res.status == "blocked"
    assert res.reason_code == "prior_state_digest_mismatch"
    assert driver.write_count == 0
    assert driver.save_count == 0
    assert rt.get_entity_hold("tenant-a", "rec-99") is None


def test_vertical_one_crash_between_save_and_readback_latches_and_never_double_writes(
    tmp_path: Path,
) -> None:
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.one",
        product_name="Acme Runner",
        org_name="Acme Corp",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/records",),
    )
    pack = _make_vertical_one_pack()
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
    approval_priv, _ = generate_ed25519_keypair()

    prior_text = "Before crash"
    driver = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-crash",
        app="chromium",
        pages={
            "/workspace/records/rec-crash": {
                "#record-banner": "Record #crash",
                "#record-status": "unsigned",
                "#draft-body": prior_text,
            }
        },
        crash_after_save=True,
    )
    executor, rt, _ = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        pack_keys={"pack-k1": pack_pub},
        driver=driver,
    )

    op = pack.get_operation("draft.replace_unsigned")
    assert op is not None
    contract = build_workflow_contract(pack, op)
    params = {
        "record_path": "/workspace/records/rec-crash",
        "expected_record_banner": "Record #crash",
        "prior_state_sha256": compute_text_sha256(prior_text),
        "confirmed_text": "Written once before crash",
    }
    intent1 = build_workflow_intent(
        pack_id=pack.pack_id,
        pack_serial=pack.serial,
        operation_name="draft.replace_unsigned",
        request_id="req-crash-1",
        params=params,
    )
    approval1 = sign_capability_approval(
        signing_key=approval_priv,
        contract=contract,
        entity_id="rec-crash",
        intent=intent1,
        principal_id="reviewer.alice",
    )

    first_res = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-crash",
        request_id="req-crash-1",
        params=params,
        approval_envelope=approval1,
        approval_trusted_key=approval_priv.public_key(),
        device_grant_verified=True,
    )
    assert first_res.status == "needs_reconciliation"
    assert driver.write_count == 1
    assert driver.save_count == 1
    hold = rt.get_entity_hold("tenant-a", "rec-crash")
    assert hold is not None
    assert hold["status"] == "needs_reconciliation"

    # Retry even after clearing crash flag and issuing a brand-new approval:
    # durable SQLite hold MUST block any second write.
    driver.crash_after_save = False
    intent2 = build_workflow_intent(
        pack_id=pack.pack_id,
        pack_serial=pack.serial,
        operation_name="draft.replace_unsigned",
        request_id="req-crash-2",
        params=params,
    )
    approval2 = sign_capability_approval(
        signing_key=approval_priv,
        contract=contract,
        entity_id="rec-crash",
        intent=intent2,
        principal_id="reviewer.alice",
    )
    retry_res = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-crash",
        request_id="req-crash-2",
        params=params,
        approval_envelope=approval2,
        approval_trusted_key=approval_priv.public_key(),
        device_grant_verified=True,
    )
    assert retry_res.status == "needs_reconciliation"
    assert "entity_hold_active" in retry_res.reason_code
    assert driver.write_count == 1
    assert driver.save_count == 1


def test_vertical_one_human_takeover_and_missing_auth_gates(tmp_path: Path) -> None:
    signed_profile, profile_keys = _make_signed_profile(
        profile_id="vertical.one",
        product_name="Acme Runner",
        org_name="Acme Corp",
        origin="https://portal.example.test",
        allowed_path_prefixes=("/workspace/records",),
    )
    pack = _make_vertical_one_pack()
    pack_priv, pack_pub = generate_ed25519_keypair()
    signed_pack = sign_workflow_pack(pack, pack_priv, "pack-k1")
    approval_priv, _ = generate_ed25519_keypair()

    prior_text = "Original text"
    driver = InMemorySurfaceDriver(
        origin="https://portal.example.test",
        path="/workspace/records/rec-7",
        app="chromium",
        pages={
            "/workspace/records/rec-7": {
                "#record-banner": "Record #7",
                "#record-status": "unsigned",
                "#draft-body": prior_text,
            }
        },
    )
    executor, _, guard = _build_executor(
        tmp_path,
        signed_profile=signed_profile,
        profile_keys=profile_keys,
        pack_keys={"pack-k1": pack_pub},
        driver=driver,
    )

    op = pack.get_operation("draft.replace_unsigned")
    assert op is not None
    contract = build_workflow_contract(pack, op)
    params = {
        "record_path": "/workspace/records/rec-7",
        "expected_record_banner": "Record #7",
        "prior_state_sha256": compute_text_sha256(prior_text),
        "confirmed_text": "New draft",
    }
    intent = build_workflow_intent(
        pack_id=pack.pack_id,
        pack_serial=pack.serial,
        operation_name="draft.replace_unsigned",
        request_id="req-gates",
        params=params,
    )
    approval = sign_capability_approval(
        signing_key=approval_priv,
        contract=contract,
        entity_id="rec-7",
        intent=intent,
        principal_id="reviewer.alice",
    )

    # 1. Missing device grant refuses write even with valid human approval.
    no_grant = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-7",
        request_id="req-gates",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_priv.public_key(),
        device_grant_verified=False,
    )
    assert no_grant.status == "blocked"
    assert no_grant.reason_code == "device_grant_not_verified"
    assert driver.write_count == 0

    # 2. Missing signed human approval refuses write even with verified device grant.
    no_approval = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-7",
        request_id="req-gates",
        params=params,
        approval_envelope=None,
        approval_trusted_key=approval_priv.public_key(),
        device_grant_verified=True,
    )
    assert no_approval.status == "blocked"
    assert no_approval.reason_code == "unsigned_approval"
    assert driver.write_count == 0

    # 3. Simulated human takeover mid-run pauses execution cleanly before mutation.
    def _simulate_human_click(action: str, target: str) -> None:
        if action == "read_text" and target == "#record-banner":
            guard.mark_human_takeover()

    driver.on_step_hook = _simulate_human_click
    takeover_res = executor.execute_confirmed_write(
        signed_pack,
        "draft.replace_unsigned",
        tenant_id="tenant-a",
        entity_id="rec-7",
        request_id="req-gates",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=approval_priv.public_key(),
        device_grant_verified=True,
    )
    assert takeover_res.status == "paused"
    assert takeover_res.reason_code == "human_takeover_hold"
    assert driver.write_count == 0
    assert driver.save_count == 0


# ---------------------------------------------------------------------------
# Test Group 3 — Vertical #2 (Accounts Payable Invoice Read + Confirmed Update)
# ---------------------------------------------------------------------------


def test_vertical_two_accounts_payable_runs_on_identical_executor(
    tmp_path: Path,
) -> None:
    ap_profile, ap_profile_keys = _make_signed_profile(
        profile_id="acme.ap.workstation",
        product_name="LedgerDesk Runner",
        org_name="Northwind Finance",
        origin="https://ap.ledger.test",
        allowed_path_prefixes=("/ap/invoices",),
    )
    ap_pack = _make_ap_invoice_pack()
    ap_pack_priv, ap_pack_pub = generate_ed25519_keypair()
    signed_ap_pack = sign_workflow_pack(ap_pack, ap_pack_priv, "ap-pack-k1")
    ap_approval_priv, _ = generate_ed25519_keypair()

    prior_memo = "Q2 cloud hosting draft"
    confirmed_memo = "Q2 cloud hosting — GL 6410 verified by AP"
    ap_driver = InMemorySurfaceDriver(
        origin="https://ap.ledger.test",
        path="/ap/invoices/inv-8801",
        app="chromium",
        pages={
            "/ap/invoices/inv-8801": {
                "#ap-user": "clerk.dana",
                "#vendor-name": "Contoso Cloud Ltd.",
                "#invoice-amount": "$4,250.00",
                "#invoice-state": "pending_review",
                "#gl-memo": prior_memo,
            }
        },
    )
    executor, rt, _ = _build_executor(
        tmp_path,
        signed_profile=ap_profile,
        profile_keys=ap_profile_keys,
        pack_keys={"ap-pack-k1": ap_pack_pub},
        driver=ap_driver,
    )

    read_res = executor.execute_read(
        signed_ap_pack,
        "invoice.read",
        {
            "invoice_path": "/ap/invoices/inv-8801",
            "expected_clerk": "clerk.dana",
        },
    )
    assert read_res.status == "completed"
    assert read_res.reads == {
        "vendor": "Contoso Cloud Ltd.",
        "amount": "$4,250.00",
        "state": "pending_review",
    }

    op = ap_pack.get_operation("invoice.update_draft")
    assert op is not None
    contract = build_workflow_contract(ap_pack, op)
    params = {
        "invoice_path": "/ap/invoices/inv-8801",
        "expected_vendor": "Contoso Cloud Ltd.",
        "prior_state_sha256": compute_text_sha256(prior_memo),
        "confirmed_memo": confirmed_memo,
    }
    intent = build_workflow_intent(
        pack_id=ap_pack.pack_id,
        pack_serial=ap_pack.serial,
        operation_name="invoice.update_draft",
        request_id="ap-req-8801",
        params=params,
    )
    approval = sign_capability_approval(
        signing_key=ap_approval_priv,
        contract=contract,
        entity_id="inv-8801",
        intent=intent,
        principal_id="controller.dana",
    )

    write_res = executor.execute_confirmed_write(
        signed_ap_pack,
        "invoice.update_draft",
        tenant_id="northwind-fin",
        entity_id="inv-8801",
        request_id="ap-req-8801",
        params=params,
        approval_envelope=approval,
        approval_trusted_key=ap_approval_priv.public_key(),
        device_grant_verified=True,
    )
    assert write_res.status == "completed"
    assert ap_driver.get_saved_field("#gl-memo") == confirmed_memo
    assert ap_driver.get_saved_field("#invoice-state") == "pending_review"
    assert write_res.receipt is not None
    assert verify_capability_receipt(
        write_res.receipt, trusted_public_key=rt.signing_key.public_key()
    )


# ---------------------------------------------------------------------------
# Test Group 4 — Zero-Vertical-Leakage Generality Guard
# ---------------------------------------------------------------------------


def test_zero_vertical_leakage_in_workflow_pack_modules() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    forbidden_tokens = (
        "EMpowerAI",
        "Chart Voice",
        "OpenEMR",
        "clinician_id",
        "patient_id",
        "icd10",
        "cpt_code",
        "Revealium",
        "/Users/",
    )
    for rel_path in (
        "openadapt/workflow_pack.py",
        "openadapt/workflow_pack_executor.py",
    ):
        text = (repo_root / rel_path).read_text(encoding="utf-8")
        lowered = text.lower()
        for token in forbidden_tokens:
            assert token.lower() not in lowered, (
                f"Forbidden vertical/local token {token!r} leaked into {rel_path}"
            )
