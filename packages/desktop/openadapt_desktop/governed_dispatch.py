"""End-to-end governed dispatch bridging RunnerTransport and FlowGovernanceShell.

Keeps ``hosted_runner.py`` untouched and compact while providing a cohesive,
transport-agnostic dispatcher that works identically across:

- ``OpenAdaptCloudTransport`` (OpenAdapt Cloud HTTPS)
- ``DirectControlPlaneTransport`` (BYOCP direct HTTPS/mTLS)
- ``OfflinePolicyTransport`` (air-gapped local policy & queue)

Each leased ``RunnerJob`` is verified against live revocations, executed
through ``FlowGovernanceShell.execute_governed_workflow(...)`` using canonical
OpenAdapt Flow workflows, and settled by posting a signed
``CapabilityReceipt`` back through ``RunnerTransport.post_receipt(...)``.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from openadapt.collection_disposition import DispositionSession
from openadapt.device_grant import SignedDeviceGrant
from openadapt.flow_governance_shell import (
    FlowExecutionOutcome,
    FlowGovernanceShell,
    GovernanceRunResult,
    SignedGovernanceApproval,
    WorkstationDeliveryGuard,
)
from openadapt.runner_transport import (
    HeartbeatRequest,
    HeartbeatResponse,
    PollJobsRequest,
    ReceiptAck,
    ReceiptSubmission,
    RunnerJob,
    RunnerTransport,
)
from openadapt.staged_cart import StagedCartPlan
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import WorkstationProfile, canonical_json_bytes

_STATUS_TO_WIRE_OUTCOME: dict[str, tuple[str, bool]] = {
    "confirmed": ("COMPLETED", False),
    "blocked_policy": ("BLOCKED_POLICY", False),
    "rejected": ("HALTED_BEFORE_EFFECT", False),
    "needs_reconciliation": ("RECONCILIATION_REQUIRED", True),
}


@dataclass(frozen=True)
class GovernedDispatchResult:
    """Result of dispatching one leased ``RunnerJob`` through governance."""

    job: RunnerJob
    run_result: GovernanceRunResult
    receipt_submission: ReceiptSubmission
    receipt_ack: ReceiptAck


def _default_state_sha(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


def _coerce_device_grant(
    explicit: SignedDeviceGrant | None,
    raw_payload: Mapping[str, Any],
) -> SignedDeviceGrant | None:
    if explicit is not None:
        return explicit
    raw = raw_payload.get("device_grant")
    if isinstance(raw, SignedDeviceGrant):
        return raw
    if isinstance(raw, Mapping):
        return SignedDeviceGrant.model_validate(raw)
    return None


def _coerce_approval(
    explicit: SignedGovernanceApproval | None,
    raw_payload: Mapping[str, Any],
) -> SignedGovernanceApproval | None:
    if explicit is not None:
        return explicit
    raw = raw_payload.get("signed_approval")
    if isinstance(raw, SignedGovernanceApproval):
        return raw
    if isinstance(raw, Mapping):
        return SignedGovernanceApproval.model_validate(raw)
    return None


class GovernedRunnerDispatcher:
    """Cohesive dispatcher wiring ``RunnerTransport`` -> ``FlowGovernanceShell`` -> receipt."""

    def __init__(
        self,
        *,
        transport: RunnerTransport,
        governance_shell: FlowGovernanceShell,
        workstation_profile: WorkstationProfile,
        workstation_guard: WorkstationGuard,
        trusted_device_grant_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey],
        trusted_approval_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey],
        workflow_resolver: Callable[[RunnerJob], Any],
        flow_runner: Callable[
            [Any, WorkstationDeliveryGuard, Mapping[str, Any]], FlowExecutionOutcome
        ]
        | None = None,
        flow_backend: Any = None,
        independent_readback: Callable[[RunnerJob, FlowExecutionOutcome], bool] | None = None,
        staged_cart_provider: Callable[
            [RunnerJob],
            tuple[
                StagedCartPlan,
                Callable[
                    [FlowExecutionOutcome],
                    tuple[Sequence[str | Mapping[str, Any]], str],
                ],
            ]
            | None,
        ]
        | None = None,
        disposition_provider: Callable[[RunnerJob], DispositionSession | None] | None = None,
        per_save_approver: Callable[[str, str, str], bool] | None = None,
        allowed_surfaces: Iterable[str] | None = None,
        read_only: bool = False,
        panic_stop_event: threading.Event | None = None,
        dialog_halt_probe: Callable[[], str | None] | None = None,
        runner_id: str = "runner-local",
        runner_session_id: str = "session-local",
        tenant_id: str = "default",
    ) -> None:
        self.transport = transport
        self.governance_shell = governance_shell
        self.workstation_profile = workstation_profile
        self.workstation_guard = workstation_guard
        self.trusted_device_grant_keys = trusted_device_grant_keys
        self.trusted_approval_keys = trusted_approval_keys
        self.workflow_resolver = workflow_resolver
        self.flow_runner = flow_runner
        self.flow_backend = flow_backend
        self.independent_readback = independent_readback
        self.staged_cart_provider = staged_cart_provider
        self.disposition_provider = disposition_provider
        self.per_save_approver = per_save_approver
        self.allowed_surfaces = tuple(allowed_surfaces) if allowed_surfaces is not None else None
        self.read_only = read_only
        self.panic_stop_event = panic_stop_event
        self.dialog_halt_probe = dialog_halt_probe
        self.runner_id = runner_id
        self.runner_session_id = runner_session_id
        self.tenant_id = tenant_id

    def status(self) -> dict[str, Any]:
        """Return transport and profile status metadata."""
        return {
            "transport_mode": self.transport.transport_mode,
            "transport_origin": self.transport.origin,
            "runner_id": self.runner_id,
            "runner_session_id": self.runner_session_id,
            "workstation_profile_id": self.workstation_profile.profile_id,
        }

    def poll_jobs(
        self,
        *,
        max_jobs: int = 1,
        wait_seconds: int = 0,
        lease_seconds: int = 900,
    ) -> tuple[RunnerJob, ...]:
        """Poll queued jobs through the configured ``RunnerTransport``."""
        return self.transport.poll_jobs(
            PollJobsRequest(
                runner_session_id=self.runner_session_id,
                max_jobs=max_jobs,
                wait_seconds=wait_seconds,
                lease_seconds=lease_seconds,
            )
        )

    def heartbeat(
        self,
        *,
        state: str = "idle",
        active_run_id: str | None = None,
    ) -> HeartbeatResponse:
        """Send a liveness heartbeat over the configured ``RunnerTransport``."""
        return self.transport.heartbeat(
            HeartbeatRequest(
                runner_id=self.runner_id,
                runner_session_id=self.runner_session_id,
                state=state,
                active_run_id=active_run_id,
            )
        )

    def dispatch_job(
        self,
        job: RunnerJob,
        *,
        device_grant: SignedDeviceGrant | None = None,
        signed_approval: SignedGovernanceApproval | None = None,
        entity_id: str | None = None,
        tenant_id: str | None = None,
        pre_state_sha256: str | None = None,
        expected_post_state_sha256: str | None = None,
        target_origin: str | None = None,
        target_path: str | None = None,
        target_app: str | None = None,
        target_window_title: str | None = None,
    ) -> GovernedDispatchResult:
        """Execute one leased ``RunnerJob`` through ``FlowGovernanceShell`` and post its receipt."""
        raw_payload = job.raw_payload or {}
        resolved_tenant = (
            tenant_id or str(raw_payload.get("tenant_id") or "").strip() or self.tenant_id
        )
        resolved_entity = (
            entity_id or str(raw_payload.get("entity_id") or "").strip() or f"entity:{job.run_id}"
        )
        resolved_pre_sha = (
            pre_state_sha256
            or str(raw_payload.get("pre_state_sha256") or "").strip()
            or _default_state_sha(f"pre:{job.dispatch_id}:{job.run_id}")
        )
        resolved_post_sha = (
            expected_post_state_sha256
            or str(raw_payload.get("expected_post_state_sha256") or "").strip()
            or hashlib.sha256(
                canonical_json_bytes({"dispatch_id": job.dispatch_id, "params": job.params})
            ).hexdigest()
        )

        resolved_grant = _coerce_device_grant(device_grant, raw_payload)
        resolved_approval = _coerce_approval(signed_approval, raw_payload)
        workflow = self.workflow_resolver(job)

        def _revocation_probe() -> str | None:
            rev = self.transport.check_revocation(
                runner_id=self.runner_id,
                pack_id=job.pack_id,
            )
            if rev.revoked:
                return rev.reason or "transport_revoked"
            return None

        staged_cart_plan: StagedCartPlan | None = None
        staged_cart_readback_provider: (
            Callable[
                [FlowExecutionOutcome],
                tuple[Sequence[str | Mapping[str, Any]], str],
            ]
            | None
        ) = None
        if self.staged_cart_provider is not None:
            cart_bundle = self.staged_cart_provider(job)
            if cart_bundle is not None:
                staged_cart_plan, staged_cart_readback_provider = cart_bundle

        disposition_session = (
            self.disposition_provider(job) if self.disposition_provider is not None else None
        )
        bound_readback = (
            (lambda outcome: self.independent_readback(job, outcome))
            if self.independent_readback is not None
            else None
        )

        run_result = self.governance_shell.execute_governed_workflow(
            workflow=workflow,
            tenant_id=resolved_tenant,
            entity_id=resolved_entity,
            operation_id=job.dispatch_id,
            intent=dict(job.params),
            pre_state_sha256=resolved_pre_sha,
            expected_post_state_sha256=resolved_post_sha,
            workstation_profile=self.workstation_profile,
            workstation_guard=self.workstation_guard,
            device_grant=resolved_grant,
            trusted_device_grant_keys=self.trusted_device_grant_keys,
            signed_approval=resolved_approval,
            trusted_approval_keys=self.trusted_approval_keys,
            allowed_surfaces=self.allowed_surfaces,
            read_only=self.read_only,
            flow_runner=self.flow_runner,
            flow_backend=self.flow_backend,
            independent_readback=bound_readback,
            staged_cart_plan=staged_cart_plan,
            staged_cart_readback_provider=staged_cart_readback_provider,
            disposition_session=disposition_session,
            per_save_approver=self.per_save_approver,
            panic_stop_event=self.panic_stop_event,
            dialog_halt_probe=self.dialog_halt_probe,
            revocation_probe=_revocation_probe,
            target_origin=target_origin,
            target_path=target_path,
            target_app=target_app,
            target_window_title=target_window_title,
        )

        wire_outcome, uncertain = _STATUS_TO_WIRE_OUTCOME[run_result.status]
        submission = ReceiptSubmission(
            dispatch_id=job.dispatch_id,
            run_id=job.run_id,
            outcome=wire_outcome,
            receipt_sha256=run_result.receipt.receipt_sha256,
            uncertain_delivery=uncertain,
            metadata={
                "transport_mode": self.transport.transport_mode,
                "status": run_result.status,
                "detail": run_result.detail,
                "capability_receipt": run_result.receipt.to_dict(),
            },
        )
        ack = self.transport.post_receipt(submission)
        return GovernedDispatchResult(
            job=job,
            run_result=run_result,
            receipt_submission=submission,
            receipt_ack=ack,
        )

    def poll_and_dispatch_once(
        self,
        *,
        max_jobs: int = 1,
        wait_seconds: int = 0,
        lease_seconds: int = 900,
    ) -> tuple[GovernedDispatchResult, ...]:
        """Poll leased jobs from transport and dispatch each through governance."""
        jobs = self.poll_jobs(
            max_jobs=max_jobs,
            wait_seconds=wait_seconds,
            lease_seconds=lease_seconds,
        )
        return tuple(self.dispatch_job(job) for job in jobs)


__all__ = [
    "GovernedDispatchResult",
    "GovernedRunnerDispatcher",
]
