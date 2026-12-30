# ruff: noqa: E402
"""End-to-end tests for GovernedRunnerDispatcher across Cloud, BYOCP, and Offline transports."""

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

_REPO_ROOT = Path(__file__).resolve().parents[4]
_FLOW_PKG_ROOT = _REPO_ROOT / "packages" / "flow"
_DESKTOP_PKG_ROOT = _REPO_ROOT / "packages" / "desktop"
for _p in (_REPO_ROOT, _FLOW_PKG_ROOT, _DESKTOP_PKG_ROOT):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
pytest.importorskip("openadapt_flow")

from openadapt.capability_actuators import (
    CapabilityReceipt,
    compute_intent_sha256,
    verify_capability_receipt,
)
from openadapt.device_grant import sign_device_grant
from openadapt.dispatch_journal import DispatchJournal, JournalPhase
from openadapt.flow_governance_shell import (
    FlowExecutionOutcome,
    FlowGovernanceShell,
    WorkstationDeliveryGuard,
    compute_workflow_digest,
    sign_governance_approval,
)
from openadapt.runner_transport import (
    DirectControlPlaneTransport,
    OfflinePolicyTransport,
    OpenAdaptCloudTransport,
    RevocationListPayload,
    RunnerJob,
    sign_revocation_list,
)
from openadapt.workflow_pack import (
    FlowOperationContract,
    WorkflowPack,
    compute_flow_bundle_sha256,
    sign_workflow_pack,
)
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import (
    GuardPolicy,
    WorkstationProfile,
    generate_ed25519_keypair,
    reference_accounts_payable_profile,
    sign_workstation_profile,
)
from openadapt_flow.ir import ActionKind, Step, Workflow

from openadapt_desktop.governed_dispatch import GovernedRunnerDispatcher

_NOW = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _make_workflow(name: str = "update_vendor_record") -> Workflow:
    return Workflow(
        name=name,
        steps=[
            Step(
                id="click_field",
                action=ActionKind.CLICK,
                target="vendor_status",
                intent="Focus vendor status field",
            ),
            Step(
                id="type_value",
                action=ActionKind.TYPE,
                target="vendor_status",
                text="approved",
                intent="Enter approved vendor status",
            ),
        ],
    )


def _make_stub_flow_runner():
    def _runner(
        workflow: Any,
        delivery_guard: WorkstationDeliveryGuard,
        params: dict[str, Any],
    ) -> FlowExecutionOutcome:
        for step in workflow.steps:
            delivery_guard.check_before_delivery(
                step.id,
                str(getattr(step.action, "value", step.action)),
                str(step.intent or ""),
            )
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


def _make_signed_profile_and_keys() -> tuple[
    Any,
    WorkstationProfile,
    dict[str, Any],
    Ed25519PrivateKey,
    Any,
]:
    profile_priv, profile_pub = generate_ed25519_keypair()
    endpoint_priv, endpoint_pub = generate_ed25519_keypair()
    profile = reference_accounts_payable_profile(endpoint_pub)
    signed = sign_workstation_profile(profile, profile_priv, key_id="profile-key-1")
    return (
        signed,
        profile,
        {"profile-key-1": profile_pub},
        endpoint_priv,
        endpoint_pub,
    )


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


def _make_mock_http_transport(
    *,
    jobs_queue: list[dict[str, Any]],
    posted_receipts: list[dict[str, Any]],
    revoked: bool = False,
) -> httpx.MockTransport:
    no_store = {"Cache-Control": "no-store"}

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/runners/poll":
            batch = list(jobs_queue)
            jobs_queue.clear()
            return httpx.Response(200, json={"jobs": batch}, headers=no_store)
        if path == "/api/runners/revocations":
            return httpx.Response(
                200,
                json={
                    "revoked": revoked,
                    "revoked_ids": ["runner-revoked"] if revoked else [],
                    "checked_at_iso": _iso(_NOW),
                    "reason": "revoked_by_admin" if revoked else "",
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
        if path == "/api/runners/heartbeat":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={
                    "runner_id": body["runner_id"],
                    "runner_session_id": body["runner_session_id"],
                    "acknowledged_at_iso": _iso(_NOW),
                    "next_poll_seconds": 15,
                    "revoked": revoked,
                },
                headers=no_store,
            )
        return httpx.Response(404, json={"detail": "not found"}, headers=no_store)

    return httpx.MockTransport(_handler)


@pytest.mark.parametrize("mode", ["openadapt_cloud", "direct_control_plane", "offline_policy"])
def test_governed_dispatcher_end_to_end_across_all_three_transports(
    tmp_path: Path,
    mode: str,
) -> None:
    """Prove Cloud, BYOCP, and Offline transports execute Flow via FlowGovernanceShell."""
    signed_profile, profile, profile_keys, endpoint_priv, endpoint_pub = (
        _make_signed_profile_and_keys()
    )
    grant_priv, grant_pub = generate_ed25519_keypair()
    approval_priv, approval_pub = generate_ed25519_keypair()
    receipt_priv = Ed25519PrivateKey.generate()

    workflow = _make_workflow(f"wf_{mode}")
    params = {"vendor_id": "V-100", "status": "approved"}
    dispatch_id = f"disp-{mode}-1"
    run_id = f"run-{mode}-1"
    raw_payload = _make_signed_job_payload(
        workflow=workflow,
        dispatch_id=dispatch_id,
        run_id=run_id,
        tenant_id="tenant-acme",
        entity_id="vendor-V-100",
        params=params,
        grant_priv=grant_priv,
        approval_priv=approval_priv,
    )

    posted_receipts: list[dict[str, Any]] = []
    if mode == "openadapt_cloud":
        jobs_queue = [
            {
                "dispatch_id": dispatch_id,
                "run_id": run_id,
                "workflow_id": workflow.name,
                "params": params,
                **raw_payload,
            }
        ]
        client = httpx.Client(
            base_url="https://api.openadapt.ai",
            transport=_make_mock_http_transport(
                jobs_queue=jobs_queue,
                posted_receipts=posted_receipts,
            ),
        )
        transport: Any = OpenAdaptCloudTransport(
            origin="https://api.openadapt.ai",
            runner_token="oar_" + "a" * 64,
            client=client,
        )
    elif mode == "direct_control_plane":
        jobs_queue = [
            {
                "dispatch_id": dispatch_id,
                "run_id": run_id,
                "workflow_id": workflow.name,
                "params": params,
                **raw_payload,
            }
        ]
        client = httpx.Client(
            base_url=profile.control_plane.origin,
            transport=_make_mock_http_transport(
                jobs_queue=jobs_queue,
                posted_receipts=posted_receipts,
            ),
        )
        transport = DirectControlPlaneTransport(
            signed_profile=signed_profile,
            profile_trusted_keys=profile_keys,
            runner_token="byocp-token-01",
            client=client,
            clock=lambda: _NOW,
        )
    else:
        signed_pack = sign_workflow_pack(
            WorkflowPack(
                pack_id="acme.vendor.ops",
                serial=1,
                issued_at=_iso(_NOW - timedelta(minutes=5)),
                expires_at=_iso(_NOW + timedelta(hours=24)),
                operations=(
                    FlowOperationContract(
                        operation_name="op_update",
                        action_kind="read_only",
                        flow_bundle_sha256=compute_flow_bundle_sha256({"workflow": workflow.name}),
                        entry_workflow_id=workflow.name,
                        target_surfaces=("web",),
                    ),
                ),
            ),
            endpoint_priv,
            key_id="endpoint-key-1",
        )
        rev_list = sign_revocation_list(
            RevocationListPayload(
                serial=1,
                issued_at_iso=_iso(_NOW - timedelta(minutes=5)),
                expires_at_iso=_iso(_NOW + timedelta(hours=6)),
            ),
            endpoint_priv,
            key_id="endpoint-key-1",
        )
        transport = OfflinePolicyTransport(
            signed_profile=signed_profile,
            profile_trusted_keys=profile_keys,
            signed_packs=(signed_pack,),
            signed_revocation_list=rev_list,
            revocation_trusted_keys={"endpoint-key-1": endpoint_pub},
            lease_expires_at_iso=_iso(_NOW + timedelta(hours=4)),
            runner_id="offline-runner-01",
            clock=lambda: _NOW,
        )
        transport.enqueue_local_job(
            RunnerJob(
                dispatch_id=dispatch_id,
                run_id=run_id,
                workflow_id=workflow.name,
                pack_id="acme.vendor.ops",
                params=params,
                raw_payload=raw_payload,
            )
        )

    journal = DispatchJournal(tmp_path / f"journal_{mode}.sqlite3")
    shell = FlowGovernanceShell(
        dispatch_journal=journal,
        signing_key=receipt_priv,
        clock=lambda: _NOW,
    )
    guard = WorkstationGuard(
        policy=GuardPolicy(require_unlocked_screen=True),
        screen_lock_probe=lambda: False,
    )
    dispatcher = GovernedRunnerDispatcher(
        transport=transport,
        governance_shell=shell,
        workstation_profile=profile,
        workstation_guard=guard,
        trusted_device_grant_keys={"grant-key-1": grant_pub},
        trusted_approval_keys={"approval-key-1": approval_pub},
        workflow_resolver=lambda _job: workflow,
        flow_runner=_make_stub_flow_runner(),
        runner_id=f"runner-{mode}",
        runner_session_id=f"sess-{mode}",
        tenant_id="tenant-acme",
    )

    assert dispatcher.status()["transport_mode"] == mode
    results = dispatcher.poll_and_dispatch_once()
    assert len(results) == 1
    res = results[0]

    assert res.run_result.status == "confirmed"
    assert res.receipt_submission.outcome == "COMPLETED"
    assert res.receipt_submission.uncertain_delivery is False
    assert res.receipt_ack.accepted is True
    assert res.run_result.journal_record is not None
    assert res.run_result.journal_record.phase == JournalPhase.SETTLED_CONFIRMED

    # Verify cryptographic Ed25519 signature on posted CapabilityReceipt
    raw_receipt = res.receipt_submission.metadata["capability_receipt"]
    reconstructed = CapabilityReceipt(**raw_receipt)
    assert (
        verify_capability_receipt(reconstructed, trusted_public_key=receipt_priv.public_key())
        is True
    )

    if mode in {"openadapt_cloud", "direct_control_plane"}:
        assert len(posted_receipts) == 1
        assert posted_receipts[0]["receipt_sha256"] == reconstructed.receipt_sha256
    else:
        assert len(transport.recorded_receipts) == 1
        assert transport.recorded_receipts[0].receipt_sha256 == reconstructed.receipt_sha256

    transport.close()
    journal.close()
