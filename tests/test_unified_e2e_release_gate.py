# ruff: noqa: E402
"""End-to-End Unified Enterprise Release Gate.

Proves the complete governed runner golden path in one deterministic test suite:

1. **Pack signing & runner enrollment:** Compile/load a canonical
   ``openadapt_flow.ir.Workflow`` (``CLICK``, ``TYPE``, ``READ``), sign it into
   a ``SignedWorkflowPack``, and enroll a runner via both
   ``OfflinePolicyTransport`` and ``DirectControlPlaneTransport`` (BYOCP).
2. **Normal happy path:** Execute through ``GovernedRunnerDispatcher`` ->
   ``FlowGovernanceShell`` -> canonical Flow execution with
   ``WorkstationDeliveryGuard`` -> independent readback ->
   ``SETTLED_CONFIRMED`` -> signed ``CapabilityReceipt`` verified via
   ``openadapt.runner_cli.verify_receipt(...)`` (and CLI ``verify-receipt``) ->
   operator status shows ``"Ready"``.
3. **Kill-mid-write & crash recovery:** Simulate runner death mid-mutation
   (leaving a ``DISPATCHING`` record with ``owner_boot_id="boot-1"``), boot a
   fresh ``FlowGovernanceShell`` (``boot_id="boot-2"``), verify:
   - ``sweep_stale_dispatches("boot-2")`` atomically transitions the record to
     ``UNCERTAIN_HELD``.
   - ``runner_cli`` operator status reports ``"Check the record"`` (never
     ``"Ready"``).
   - A second dispatch for the same entity is BLOCKED (``entity_hold_active``).
   - Absence reconciliation WITHOUT ``TerminalProof`` is REFUSED
     (``ReconciliationProofRequiredError``).
   - Reconciliation WITH valid ``TerminalProof`` transitions cleanly to
     ``RECONCILED_ABSENT``, releases the hold, and returns operator status to
     ``"Ready"``.
4. **Upgrade/rollback survival:** Verify ``snapshot_runner_state`` and
   ``verify_upgrade_preserves_state`` confirm holds, anti-rollback watermarks,
   and revocations survive an upgrade/rollback cleanly (and fail closed if any
   state is lost or downgraded).
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_REPO_ROOT = Path(__file__).resolve().parents[1]
_FLOW_PKG_ROOT = _REPO_ROOT / "packages" / "flow"
_DESKTOP_PKG_ROOT = _REPO_ROOT / "packages" / "desktop"
for _p in (_REPO_ROOT, _FLOW_PKG_ROOT, _DESKTOP_PKG_ROOT):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
pytest.importorskip("openadapt_flow")

from openadapt_desktop.governed_dispatch import GovernedRunnerDispatcher
from openadapt_flow.ir import ActionKind, ReadStepSpec, Step, Workflow
from openadapt_flow.records.schema import FieldSpec

from openadapt import runner_cli
from openadapt.capability_actuators import compute_intent_sha256
from openadapt.device_grant import sign_device_grant
from openadapt.dispatch_journal import (
    DispatchJournal,
    JournalPhase,
    ReconciliationProofRequiredError,
    TerminalProof,
)
from openadapt.flow_governance_shell import (
    FlowExecutionOutcome,
    FlowGovernanceShell,
    WorkstationDeliveryGuard,
    compute_workflow_digest,
    sign_governance_approval,
)
from openadapt.runner_manifest import (
    snapshot_runner_state,
    verify_upgrade_preserves_state,
)
from openadapt.runner_transport import (
    DirectControlPlaneTransport,
    EnrollmentRequest,
    OfflinePolicyTransport,
    RevocationListPayload,
    RunnerJob,
    sign_revocation_list,
)
from openadapt.workflow_pack import (
    FlowOperationContract,
    PackWatermarkStore,
    ReadbackContract,
    WorkflowPack,
    compute_flow_bundle_sha256,
    sign_workflow_pack,
    verify_workflow_pack,
)
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import (
    GuardPolicy,
    WorkstationProfile,
    generate_ed25519_keypair,
    reference_accounts_payable_profile,
    sign_workstation_profile,
)

_NOW = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _build_canonical_flow_workflow(name: str = "erp.update_purchase_order") -> Workflow:
    """Canonical openadapt_flow.ir.Workflow exercising READ, CLICK, and TYPE."""
    return Workflow(
        name=name,
        surface="web",
        steps=[
            Step(
                id="read_po_status",
                action=ActionKind.READ,
                intent="Read current purchase order status",
                read=ReadStepSpec(
                    schema_name="purchase_order",
                    field=FieldSpec(name="status"),
                    region=(0, 0, 240, 48),
                ),
            ),
            Step(
                id="click_status_field",
                action=ActionKind.CLICK,
                target="po_status_input",
                intent="Focus purchase order status field",
            ),
            Step(
                id="type_approved_status",
                action=ActionKind.TYPE,
                target="po_status_input",
                text="approved",
                intent="Enter approved status and submit",
            ),
        ],
    )


def _make_signed_pack(
    workflow: Workflow,
    signing_priv: Ed25519PrivateKey,
    *,
    pack_id: str = "acme.erp.po_ops",
    serial: int = 1,
    key_id: str = "endpoint-key-1",
):
    bundle_sha = compute_flow_bundle_sha256(
        {
            "workflow_name": workflow.name,
            "steps": [
                {"id": s.id, "action": str(getattr(s.action, "value", s.action))}
                for s in workflow.steps
            ],
        }
    )
    pack = WorkflowPack(
        pack_id=pack_id,
        serial=serial,
        issued_at=_iso(_NOW - timedelta(minutes=5)),
        expires_at=_iso(_NOW + timedelta(hours=24)),
        operations=(
            FlowOperationContract(
                operation_name="update_po",
                action_kind="mutation",
                flow_bundle_sha256=bundle_sha,
                entry_workflow_id=workflow.name,
                target_surfaces=("web",),
                identity_selector="[data-testid='po-number']",
                first_mutation_step_id="click_status_field",
                readback=ReadbackContract(
                    mode="fresh_get_separate_context",
                    readback_path="/erp/purchase-orders",
                    target_selector="[data-testid='po-status']",
                    expected_value_param="status",
                ),
            ),
        ),
    )
    return sign_workflow_pack(pack, signing_priv, key_id=key_id)


def _make_guard() -> WorkstationGuard:
    policy = GuardPolicy(
        require_unlocked_screen=True,
        allowed_apps=(),
    )
    return WorkstationGuard(policy, screen_lock_probe=lambda: False)


def _make_signed_job_payload(
    *,
    workflow: Workflow,
    dispatch_id: str,
    run_id: str,
    tenant_id: str,
    entity_id: str,
    params: dict[str, Any],
    grant_priv: Ed25519PrivateKey,
    approval_priv: Ed25519PrivateKey,
) -> dict[str, Any]:
    intent_sha = compute_intent_sha256(params)
    wf_digest = compute_workflow_digest(workflow)
    grant = sign_device_grant(
        grant_priv,
        grant_id=f"grant-{dispatch_id}",
        device_id="workstation-01",
        tenant_id=tenant_id,
        session_id=f"sess-{run_id}",
        operation_id=dispatch_id,
        intent_sha256=intent_sha,
        key_id="grant-key-1",
        now=_NOW,
    )
    approval = sign_governance_approval(
        approval_priv,
        approval_id=f"appr-{dispatch_id}",
        principal_id="operator-alice",
        tenant_id=tenant_id,
        operation_id=dispatch_id,
        intent_sha256=intent_sha,
        workflow_digest=wf_digest,
        key_id="approval-key-1",
        now=_NOW,
    )
    return {
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "pre_state_sha256": _sha(f"pre-{dispatch_id}"),
        "expected_post_state_sha256": _sha(f"post-{dispatch_id}"),
        "device_grant": grant.model_dump(mode="json"),
        "signed_approval": approval.model_dump(mode="json"),
    }


def _make_byocp_mock_transport(
    *,
    jobs_queue: list[dict[str, Any]],
    posted_receipts: list[dict[str, Any]],
) -> httpx.MockTransport:
    no_store = {"Cache-Control": "no-store"}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/runners/register":
            return httpx.Response(
                201,
                json={
                    "runner_id": "runner-byocp-01",
                    "runner_session_id": "sess-byocp-01",
                    "runner_token": "oar_" + "b" * 64,
                    "token_expires_at_iso": _iso(_NOW + timedelta(hours=8)),
                    "organization_id": "Acme Corp",
                },
                headers=no_store,
            )
        if path == "/api/runners/poll":
            batch = list(jobs_queue)
            jobs_queue.clear()
            return httpx.Response(200, json={"jobs": batch}, headers=no_store)
        if path == "/api/runners/revocations":
            return httpx.Response(
                200,
                json={
                    "revoked": False,
                    "revoked_ids": [],
                    "checked_at_iso": _iso(_NOW),
                    "reason": "",
                },
                headers=no_store,
            )
        if path.startswith("/api/runners/runs/") and path.endswith("/callback"):
            body = json.loads(request.content.decode("utf-8"))
            posted_receipts.append(body)
            return httpx.Response(
                200,
                json={
                    "run_id": body["run_id"],
                    "outcome": body["outcome"],
                    "status": "accepted",
                    "acknowledged_at_iso": _iso(_NOW),
                },
                headers=no_store,
            )
        return httpx.Response(404, json={"detail": "not found"}, headers=no_store)

    return httpx.MockTransport(_handler)


def _make_flow_runner(guard_checks: list[str]):
    def _runner(
        workflow: Any,
        delivery_guard: WorkstationDeliveryGuard,
        params: dict[str, Any],
    ) -> FlowExecutionOutcome:
        del params
        for step in workflow.steps:
            action_name = str(getattr(step.action, "value", step.action))
            delivery_guard.check_before_delivery(
                step.id,
                action_name,
                str(step.intent or ""),
            )
            guard_checks.append(f"{step.id}:{action_name}")
        return FlowExecutionOutcome(
            completed=True,
            delivery_attempted=True,
            verified_readback=True,
            step_results=tuple(
                {
                    "step_id": s.id,
                    "ok": True,
                    "safety_halt": False,
                    "failure_category": None,
                    "delivery_attempted": True,
                    "effect_verified": True,
                }
                for s in workflow.steps
            ),
        )

    return _runner


def _setup_enterprise_authority() -> tuple[
    Any,
    WorkstationProfile,
    dict[str, Any],
    Ed25519PrivateKey,
    Any,
]:
    profile_priv, profile_pub = generate_ed25519_keypair()
    endpoint_priv, endpoint_pub = generate_ed25519_keypair()
    profile = reference_accounts_payable_profile(endpoint_pub)
    signed_profile = sign_workstation_profile(
        profile, profile_priv, key_id="profile-key-1"
    )
    return (
        signed_profile,
        profile,
        {"profile-key-1": profile_pub},
        endpoint_priv,
        endpoint_pub,
    )


def test_unified_e2e_release_gate_full_golden_path(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Full 4-step enterprise release gate: enroll -> execute -> crash/reconcile -> upgrade."""
    signed_profile, profile, profile_keys, endpoint_priv, endpoint_pub = (
        _setup_enterprise_authority()
    )
    grant_priv, grant_pub = generate_ed25519_keypair()
    approval_priv, approval_pub = generate_ed25519_keypair()
    receipt_priv, pub_b64 = generate_ed25519_keypair()
    receipt_pub = receipt_priv.public_key()

    # ------------------------------------------------------------------
    # STEP 1: Canonical Flow IR -> SignedWorkflowPack -> Enroll (Offline + BYOCP)
    # ------------------------------------------------------------------
    workflow = _build_canonical_flow_workflow()
    signed_pack = _make_signed_pack(workflow, endpoint_priv, serial=2)
    verified_pack = verify_workflow_pack(
        signed_pack,
        {"endpoint-key-1": endpoint_pub},
        min_serial=1,
        now=_NOW,
    )
    assert verified_pack.pack_id == "acme.erp.po_ops"
    assert verified_pack.serial == 2

    rev_list = sign_revocation_list(
        RevocationListPayload(
            serial=3,
            issued_at_iso=_iso(_NOW - timedelta(minutes=5)),
            expires_at_iso=_iso(_NOW + timedelta(hours=6)),
            revoked_pack_ids=("legacy.deprecated.pack",),
        ),
        endpoint_priv,
        key_id="endpoint-key-1",
    )

    enroll_req = EnrollmentRequest(
        runner_name="workstation-ap-01",
        platform="darwin",
        agent_version="0.44.0",
        engine_version="0.44.0",
        profile_id=profile.profile_id,
    )

    # 1a. Enroll via OfflinePolicyTransport
    offline_transport = OfflinePolicyTransport(
        signed_profile=signed_profile,
        profile_trusted_keys=profile_keys,
        signed_packs=(signed_pack,),
        signed_revocation_list=rev_list,
        revocation_trusted_keys={"endpoint-key-1": endpoint_pub},
        lease_expires_at_iso=_iso(_NOW + timedelta(hours=4)),
        clock=lambda: _NOW,
    )
    offline_enroll = offline_transport.enroll(enroll_req)
    assert offline_enroll.transport_mode == "offline_policy"
    assert offline_enroll.runner_session_id.startswith("offline-sess-")

    # 1b. Enroll via DirectControlPlaneTransport (BYOCP)
    byocp_jobs_queue: list[dict[str, Any]] = []
    byocp_posted_receipts: list[dict[str, Any]] = []
    byocp_client = httpx.Client(
        base_url=profile.control_plane.origin,
        transport=_make_byocp_mock_transport(
            jobs_queue=byocp_jobs_queue,
            posted_receipts=byocp_posted_receipts,
        ),
    )
    byocp_transport = DirectControlPlaneTransport(
        signed_profile=signed_profile,
        profile_trusted_keys=profile_keys,
        enrollment_token="enroll-token-byocp-01",
        client=byocp_client,
        clock=lambda: _NOW,
    )
    byocp_enroll = byocp_transport.enroll(enroll_req)
    assert byocp_enroll.transport_mode == "direct_control_plane"
    assert byocp_enroll.runner_id == "runner-byocp-01"

    # ------------------------------------------------------------------
    # STEP 2: Normal happy path -> SETTLED_CONFIRMED -> signed receipt -> "Ready"
    # ------------------------------------------------------------------
    journal_path = tmp_path / "dispatch_journal.sqlite"
    shell_boot1 = FlowGovernanceShell(
        dispatch_journal=DispatchJournal(journal_path),
        signing_key=receipt_priv,
        owner_boot_id="boot-1",
        clock=lambda: _NOW,
    )

    happy_params = {"po_number": "PO-1001", "status": "approved"}
    happy_payload = _make_signed_job_payload(
        workflow=workflow,
        dispatch_id="disp-happy-1",
        run_id="run-happy-1",
        tenant_id="tenant-acme",
        entity_id="po-PO-1001",
        params=happy_params,
        grant_priv=grant_priv,
        approval_priv=approval_priv,
    )
    byocp_jobs_queue.append(
        {
            "dispatch_id": "disp-happy-1",
            "run_id": "run-happy-1",
            "workflow_id": workflow.name,
            "pack_id": verified_pack.pack_id,
            "params": happy_params,
            **happy_payload,
        }
    )

    guard_checks: list[str] = []
    readback_calls: list[str] = []

    dispatcher = GovernedRunnerDispatcher(
        transport=byocp_transport,
        governance_shell=shell_boot1,
        workstation_profile=profile,
        workstation_guard=_make_guard(),
        trusted_device_grant_keys={"grant-key-1": grant_pub},
        trusted_approval_keys={"approval-key-1": approval_pub},
        workflow_resolver=lambda _job: workflow,
        flow_runner=_make_flow_runner(guard_checks),
        independent_readback=lambda job, _out: (
            readback_calls.append(job.dispatch_id) or True
        ),
        allowed_surfaces=("web",),
        runner_id=byocp_enroll.runner_id,
        runner_session_id=byocp_enroll.runner_session_id,
        tenant_id="tenant-acme",
    )

    results = dispatcher.poll_and_dispatch_once(max_jobs=1)
    assert len(results) == 1
    happy_result = results[0]
    assert happy_result.run_result.status == "confirmed"
    assert happy_result.run_result.journal_record is not None
    assert (
        happy_result.run_result.journal_record.phase == JournalPhase.SETTLED_CONFIRMED
    )
    assert happy_result.receipt_ack.outcome == "COMPLETED"
    assert len(byocp_posted_receipts) == 1
    assert guard_checks == [
        "read_po_status:read",
        "click_status_field:click",
        "type_approved_status:type",
    ]
    assert readback_calls == ["disp-happy-1"]

    # Verify signed CapabilityReceipt via openadapt.runner_cli.verify_receipt(...)
    assert runner_cli.verify_receipt(happy_result.run_result.receipt, receipt_pub)

    # Also verify via CLI JSON file roundtrip
    receipt_file = tmp_path / "happy_receipt.json"
    receipt_file.write_text(
        json.dumps(happy_result.run_result.receipt.to_dict()),
        encoding="utf-8",
    )
    assert runner_cli.verify_receipt(receipt_file, pub_b64) is True
    assert (
        runner_cli.main(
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
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["verified"] is True
    assert verify_out["operation_id"] == "disp-happy-1"

    # Operator status must show "Ready"
    status_ready = runner_cli.classify_operator_state(journal_path=journal_path)
    assert status_ready.state == "Ready"

    # ------------------------------------------------------------------
    # STEP 3: Kill-mid-write -> Restart (boot-2) -> Reconcile -> "Ready"
    # ------------------------------------------------------------------
    crashed_op_id = "disp-crashed-mid-write-1"
    crashed_entity_id = "po-PO-2002"
    shell_boot1.dispatch_journal.begin_dispatch(
        operation_id=crashed_op_id,
        tenant_id="tenant-acme",
        entity_id=crashed_entity_id,
        intent_sha256=_sha("intent-crashed-1"),
        pre_state_sha256=_sha("pre-crashed-1"),
        expected_post_state_sha256=_sha("post-crashed-1"),
        owner_boot_id="boot-1",
        lease_epoch=1,
    )
    crashed_rec = shell_boot1.dispatch_journal.get_record(crashed_op_id)
    assert crashed_rec is not None
    assert crashed_rec.phase == JournalPhase.DISPATCHING

    # Simulate abrupt runner death (close old handle without settling) and boot boot-2
    shell_boot1.dispatch_journal.close()

    # Boot a new FlowGovernanceShell (boot-2): startup automatically invokes
    # dispatch_journal.sweep_stale_dispatches("boot-2") to transition stale
    # DISPATCHING holds to UNCERTAIN_HELD atomically.
    shell_boot2 = FlowGovernanceShell(
        dispatch_journal=DispatchJournal(journal_path),
        signing_key=receipt_priv,
        owner_boot_id="boot-2",
        clock=lambda: _NOW + timedelta(minutes=2),
    )
    assert len(shell_boot2.swept_stale_dispatches) == 1
    assert shell_boot2.swept_stale_dispatches[0].operation_id == crashed_op_id
    assert shell_boot2.swept_stale_dispatches[0].phase == JournalPhase.UNCERTAIN_HELD
    # Calling sweep_stale_dispatches("boot-2") again is idempotent.
    assert shell_boot2.dispatch_journal.sweep_stale_dispatches("boot-2") == []

    # Operator status MUST report "Check the record" (never "Ready")
    status_held = runner_cli.classify_operator_state(journal_path=journal_path)
    assert status_held.state == "Check the record"
    assert status_held.pending_record_checks == 1
    assert runner_cli.main(["status", "--journal", str(journal_path), "--json"]) == 0
    cli_status = json.loads(capsys.readouterr().out)
    assert cli_status["state"] == "Check the record"

    # A second dispatch for the SAME entity MUST be blocked (entity_hold_active)
    blocked_params = {"po_number": "PO-2002", "status": "approved"}
    blocked_payload = _make_signed_job_payload(
        workflow=workflow,
        dispatch_id="disp-second-attempt-po-2002",
        run_id="run-second-attempt-po-2002",
        tenant_id="tenant-acme",
        entity_id=crashed_entity_id,
        params=blocked_params,
        grant_priv=grant_priv,
        approval_priv=approval_priv,
    )
    offline_transport.enqueue_local_job(
        RunnerJob(
            dispatch_id="disp-second-attempt-po-2002",
            run_id="run-second-attempt-po-2002",
            workflow_id=workflow.name,
            pack_id=verified_pack.pack_id,
            params=blocked_params,
            raw_payload=blocked_payload,
        )
    )
    blocked_guard_checks: list[str] = []
    boot2_dispatcher = GovernedRunnerDispatcher(
        transport=offline_transport,
        governance_shell=shell_boot2,
        workstation_profile=profile,
        workstation_guard=_make_guard(),
        trusted_device_grant_keys={"grant-key-1": grant_pub},
        trusted_approval_keys={"approval-key-1": approval_pub},
        workflow_resolver=lambda _job: workflow,
        flow_runner=_make_flow_runner(blocked_guard_checks),
        independent_readback=lambda _job, _out: True,
        allowed_surfaces=("web",),
        runner_id=offline_enroll.runner_id,
        runner_session_id=offline_enroll.runner_session_id,
        tenant_id="tenant-acme",
    )
    blocked_results = boot2_dispatcher.poll_and_dispatch_once(max_jobs=1)
    assert len(blocked_results) == 1
    blocked_res = blocked_results[0].run_result
    assert blocked_res.status == "needs_reconciliation"
    assert "entity_hold_active" in blocked_res.detail
    assert blocked_guard_checks == []
    assert blocked_results[0].receipt_ack.outcome == "RECONCILIATION_REQUIRED"
    assert runner_cli.verify_receipt(blocked_res.receipt, receipt_pub)

    # Absence reconciliation WITHOUT TerminalProof MUST be refused
    with pytest.raises(ReconciliationProofRequiredError):
        shell_boot2.dispatch_journal.reconcile_hold(
            crashed_op_id,
            actor_id="operator-alice",
            reason="Checked record manually without proof",
            observed_post_state_sha256=_sha("pre-crashed-1"),
            terminal_proof=None,
        )

    # Reconciliation WITH valid TerminalProof transitions to RECONCILED_ABSENT
    proof = TerminalProof(
        proof_kind="quiescence_verified_absence",
        source_id="erp-po-ledger-readback",
        observed_at_iso=_iso(_NOW + timedelta(minutes=3)),
        evidence_sha256=_sha("po-2002-still-draft-after-quiescence"),
        verified_by="operator-alice",
    )
    settled = shell_boot2.dispatch_journal.reconcile_hold(
        crashed_op_id,
        actor_id="operator-alice",
        reason="Verified PO-2002 unchanged after quiescence window",
        observed_post_state_sha256=_sha("pre-crashed-1"),
        terminal_proof=proof,
    )
    assert settled.phase == JournalPhase.RECONCILED_ABSENT

    # Operator status returns cleanly to "Ready"
    status_after_reconcile = runner_cli.classify_operator_state(
        journal_path=journal_path
    )
    assert status_after_reconcile.state == "Ready"
    assert status_after_reconcile.pending_record_checks == 0

    # ------------------------------------------------------------------
    # STEP 4: Upgrade/rollback survival (holds, watermarks, revocations)
    # ------------------------------------------------------------------
    held_for_upgrade_op = "disp-upgrade-hold-1"
    shell_boot2.dispatch_journal.begin_dispatch(
        operation_id=held_for_upgrade_op,
        tenant_id="tenant-acme",
        entity_id="po-PO-3003",
        intent_sha256=_sha("intent-upgrade-1"),
        pre_state_sha256=_sha("pre-upgrade-1"),
        expected_post_state_sha256=_sha("post-upgrade-1"),
        owner_boot_id="boot-2",
        lease_epoch=2,
    )
    shell_boot2.dispatch_journal.mark_uncertain(
        held_for_upgrade_op,
        reason="Held across planned runner upgrade",
    )

    watermark_path = tmp_path / "watermarks.sqlite"
    with PackWatermarkStore(watermark_path) as wm_store:
        wm_store.advance_pack_serial(verified_pack.pack_id, verified_pack.serial)

    revocations_path = tmp_path / "revocations.json"
    revocations_path.write_text(
        json.dumps({"revoked_ids": list(rev_list.payload.revoked_pack_ids)}),
        encoding="utf-8",
    )

    pre_upgrade_snapshot = snapshot_runner_state(
        journal_path,
        watermark_path,
        revocations_path=revocations_path,
    )
    assert held_for_upgrade_op in pre_upgrade_snapshot.active_hold_operation_ids
    assert pre_upgrade_snapshot.watermarks.get(f"pack:{verified_pack.pack_id}") == 2
    assert "legacy.deprecated.pack" in pre_upgrade_snapshot.revoked_ids

    # Clean upgrade/rollback preserves every hold, watermark, and revocation
    ok_report = verify_upgrade_preserves_state(
        journal_path,
        watermark_path,
        expected_snapshot=pre_upgrade_snapshot,
        revocations_path=revocations_path,
    )
    assert ok_report.preserved is True
    assert ok_report.reason_code == "state_preserved"
    assert ok_report.violations == ()

    # Fail-closed check: dropping revocations across an upgrade is caught
    broken_revocations_path = tmp_path / "revocations_wiped.json"
    broken_revocations_path.write_text(
        json.dumps({"revoked_ids": []}), encoding="utf-8"
    )
    broken_report = verify_upgrade_preserves_state(
        journal_path,
        watermark_path,
        expected_snapshot=pre_upgrade_snapshot,
        revocations_path=broken_revocations_path,
    )
    assert broken_report.preserved is False
    assert "legacy.deprecated.pack" in broken_report.missing_revoked_ids

    shell_boot2.dispatch_journal.close()
    byocp_client.close()
