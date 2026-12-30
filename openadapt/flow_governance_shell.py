"""Unified Governance Shell around canonical OpenAdapt Flow execution.

Enforces the Unified Convergence Architecture principle:
**Flow executes. OpenAdapt governs. Desktop operates. Transports deliver.**

Instead of introducing a parallel step interpreter or bespoke surface drivers,
``FlowGovernanceShell`` wraps a canonical ``openadapt_flow.ir.Workflow`` and
Flow ``Replayer`` with:

1. **Strict Flow Workflow Admission** (``admit_flow_workflow``): admits only
   linear UI/read/extract/switch_surface steps from ``ADMITTED_FLOW_ACTIONS``;
   refuses ``api_binding``, ``program`` graphs, undeclared surfaces, and
   mutating actions in ``read_only`` mode — failing closed BEFORE any entity
   hold or dispatch.
2. **Pre-Dispatch Cryptographic & Workstation Verification**: verifies
   ``WorkstationProfile``, ``WorkstationGuard``, ``SignedDeviceGrant``, and
   Ed25519 ``SignedGovernanceApproval`` bound to
   ``(tenant_id, operation_id, intent_sha256, workflow_digest)``.
3. **Intent-Bound Approval with Per-Save Gate**: a signed human approval with
   ``approval_mode="intent_bound"`` authorizes ordinary writes without a second
   prompt at Save time, while any Flow step marked
   ``requires_per_save_approval=True`` (or ``risk_review_required=True``) still
   pauses for fresh human confirmation before delivery.
4. **Canonical Entity Hold & Crash Recovery**: sweeps stale ``DISPATCHING``
   records on startup via ``DispatchJournal.sweep_stale_dispatches(boot_id)``,
   atomically reserves entity holds via ``DispatchJournal.begin_dispatch``,
   and settles to ``SETTLED_CONFIRMED``, ``SETTLED_REJECTED`` (only when Flow
   proves zero input was attempted), or ``UNCERTAIN_HELD``.
5. **Pre-Delivery Governance Guard**: attaches ``WorkstationDeliveryGuard``
   (implementing Flow's ``DeliveryGuard`` protocol) onto Flow's
   ``HumanYieldMonitor`` so workstation guard, undeclared dialog halts,
   revocations, panic stops, and per-save gates veto input immediately before
   backend delivery.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from openadapt.capability_actuators import (
    CAPABILITY_RECEIPT_DOMAIN,
    CapabilityReceipt,
    _receipt_signing_body,
    _utc_now_iso,
    compute_intent_sha256,
)
from openadapt.collection_disposition import DispositionSession
from openadapt.device_grant import (
    DeviceGrantVerificationError,
    SignedDeviceGrant,
    verify_device_grant,
)
from openadapt.dispatch_journal import (
    DispatchJournal,
    DispatchRecord,
    DuplicateOperationError,
    EntityHoldActiveError,
    JournalPhase,
    generate_boot_id,
)
from openadapt.staged_cart import StagedCartPlan, verify_staged_cart_readback
from openadapt.workstation_guard import WorkstationGuard
from openadapt.workstation_profile import (
    WorkstationMode,
    WorkstationProfile,
    canonical_json_bytes,
    decode_ed25519_public_key,
    parse_iso8601_utc,
)

ADMITTED_FLOW_ACTIONS: frozenset[str] = frozenset(
    {
        "click",
        "type",
        "select_option",
        "key",
        "hotkey",
        "scroll",
        "wait",
        "read",
        "extract",
        "switch_surface",
    }
)

READ_ONLY_FLOW_ACTIONS: frozenset[str] = frozenset(
    {"wait", "read", "extract", "switch_surface"}
)

GOVERNANCE_APPROVAL_SCHEMA = "openadapt.flow-governance-approval/v1"
GOVERNANCE_APPROVAL_SIGNATURE_DOMAIN = b"openadapt.flow-governance-approval.v1|"

ApprovalMode = Literal["intent_bound", "per_save"]
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _coerce_public_key(raw: str | Ed25519PublicKey) -> Ed25519PublicKey:
    if isinstance(raw, Ed25519PublicKey):
        return raw
    return decode_ed25519_public_key(raw)


def _resolve_trusted_keys(
    trusted_public_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey],
    key_id: str,
) -> list[Ed25519PublicKey]:
    if isinstance(trusted_public_keys, Mapping):
        raw = trusted_public_keys.get(key_id)
        if raw is None:
            return []
        try:
            return [_coerce_public_key(raw)]
        except ValueError:
            return []
    resolved: list[Ed25519PublicKey] = []
    for item in trusted_public_keys:
        try:
            resolved.append(_coerce_public_key(item))
        except ValueError:
            continue
    return resolved


# ---------------------------------------------------------------------------
# 1. Canonical Flow Workflow Admission
# ---------------------------------------------------------------------------


class WorkflowAdmissionError(ValueError):
    """Raised when a Flow workflow fails fail-closed governance admission."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class WorkflowAdmissionResult(BaseModel):
    """Immutable admission summary for an admitted canonical Flow ``Workflow``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_name: str
    workflow_digest: str
    step_ids: tuple[str, ...]
    per_save_approval_step_ids: tuple[str, ...]
    declared_surfaces: tuple[str, ...]
    has_mutations: bool
    read_only: bool


def compute_workflow_digest(workflow: Any) -> str:
    """Compute a deterministic SHA-256 digest of a canonical Flow ``Workflow``."""
    if hasattr(workflow, "model_dump"):
        payload = workflow.model_dump(mode="json")
    elif isinstance(workflow, Mapping):
        payload = dict(workflow)
    else:
        raise WorkflowAdmissionError(
            "invalid_workflow",
            f"workflow must be a Flow Workflow model or mapping, got {type(workflow).__name__}",
        )
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _normalize_surface_name(raw: Any) -> str | None:
    if raw is None:
        return None
    val = str(getattr(raw, "value", raw)).strip()
    return val or None


def _step_requires_per_save_approval(step: Any) -> bool:
    if bool(getattr(step, "requires_per_save_approval", False)):
        return True
    return bool(getattr(step, "risk_review_required", False))


def admit_flow_workflow(
    workflow: Any,
    *,
    allowed_surfaces: Iterable[str] | None = None,
    read_only: bool = False,
) -> WorkflowAdmissionResult:
    """Validate a canonical ``openadapt_flow.ir.Workflow`` before governance dispatch.

    Refuses:
    - Non-linear ``workflow.program`` state machines (``program_not_admitted``).
    - Empty step lists (``empty_workflow``).
    - Any step with ``api_binding`` set (``api_binding_not_admitted``).
    - Any step action outside ``ADMITTED_FLOW_ACTIONS`` (``action_not_admitted``).
    - Any workflow or step surface not in ``allowed_surfaces`` (``undeclared_surface``).
    - Any mutating action when ``read_only=True`` (``mutation_forbidden_in_read_only``).
    """
    if workflow is None:
        raise WorkflowAdmissionError("invalid_workflow", "workflow is required")

    if getattr(workflow, "program", None) is not None:
        raise WorkflowAdmissionError(
            "program_not_admitted",
            "workflow.program graphs are not admitted; linear step workflows only",
        )

    steps = getattr(workflow, "steps", None)
    if not steps:
        raise WorkflowAdmissionError(
            "empty_workflow",
            "workflow must contain at least one admitted step",
        )

    allowed_surface_set: frozenset[str] | None = (
        frozenset(s.strip() for s in allowed_surfaces if s and s.strip())
        if allowed_surfaces is not None
        else None
    )

    declared_surfaces: list[str] = []

    def _check_surface(raw_surface: Any, context: str) -> None:
        name = _normalize_surface_name(raw_surface)
        if name is None:
            return
        if name not in declared_surfaces:
            declared_surfaces.append(name)
        if allowed_surface_set is not None and name not in allowed_surface_set:
            raise WorkflowAdmissionError(
                "undeclared_surface",
                f"{context} references undeclared surface {name!r}",
            )

    _check_surface(getattr(workflow, "surface", None), "workflow")
    raw_surfaces = getattr(workflow, "surfaces", None)
    if isinstance(raw_surfaces, Mapping):
        for surf_name, surf_spec in raw_surfaces.items():
            _check_surface(surf_name, f"workflow.surfaces[{surf_name!r}]")
            spec_kind = getattr(surf_spec, "surface", None)
            if spec_kind is not None:
                _check_surface(spec_kind, f"workflow.surfaces[{surf_name!r}].surface")

    step_ids: list[str] = []
    per_save_steps: list[str] = []
    has_mutations = False

    for idx, step in enumerate(steps):
        step_id = str(getattr(step, "id", "") or f"step_{idx}").strip()
        step_ids.append(step_id)

        if getattr(step, "api_binding", None) is not None:
            raise WorkflowAdmissionError(
                "api_binding_not_admitted",
                f"step {step_id!r} carries an api_binding, which is refused by governance admission",
            )

        raw_action = getattr(step, "action", None)
        action_val = str(getattr(raw_action, "value", raw_action) or "").strip().lower()
        if action_val not in ADMITTED_FLOW_ACTIONS:
            raise WorkflowAdmissionError(
                "action_not_admitted",
                f"step {step_id!r} uses unadmitted action {action_val!r}",
            )

        _check_surface(getattr(step, "surface", None), f"step {step_id!r}")
        raw_opens = getattr(step, "opens", None)
        if isinstance(raw_opens, (list, tuple, set, frozenset)):
            for opened in raw_opens:
                _check_surface(opened, f"step {step_id!r}.opens")
        else:
            _check_surface(raw_opens, f"step {step_id!r}.opens")

        is_mutating = action_val not in READ_ONLY_FLOW_ACTIONS
        if is_mutating:
            has_mutations = True
            if read_only:
                raise WorkflowAdmissionError(
                    "mutation_forbidden_in_read_only",
                    f"step {step_id!r} action {action_val!r} is forbidden in read_only mode",
                )

        if _step_requires_per_save_approval(step):
            per_save_steps.append(step_id)

    workflow_name = str(getattr(workflow, "name", "") or "unnamed_workflow").strip()
    workflow_digest = compute_workflow_digest(workflow)
    return WorkflowAdmissionResult(
        workflow_name=workflow_name,
        workflow_digest=workflow_digest,
        step_ids=tuple(step_ids),
        per_save_approval_step_ids=tuple(per_save_steps),
        declared_surfaces=tuple(declared_surfaces),
        has_mutations=has_mutations,
        read_only=read_only,
    )


# ---------------------------------------------------------------------------
# 2. Signed Human Governance Approval
# ---------------------------------------------------------------------------


class GovernanceApprovalVerificationError(ValueError):
    """Raised when a ``SignedGovernanceApproval`` fails cryptographic or binding checks."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class SignedGovernanceApproval(BaseModel):
    """Ed25519-signed human approval bound to tenant, operation, intent, and workflow."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str
    principal_id: str
    tenant_id: str
    operation_id: str
    intent_sha256: str
    workflow_digest: str
    approval_mode: ApprovalMode = "intent_bound"
    issued_at_iso: str
    expires_at_iso: str
    key_id: str
    signature_b64: str

    @field_validator(
        "approval_id",
        "principal_id",
        "tenant_id",
        "operation_id",
        "key_id",
        "signature_b64",
    )
    @classmethod
    def _non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("intent_sha256", "workflow_digest")
    @classmethod
    def _valid_sha256(cls, value: str) -> str:
        normalized = value.strip().lower()
        if _SHA256_RE.match(normalized) is None:
            raise ValueError("digest must be 64 lowercase hex characters")
        return normalized

    @field_validator("issued_at_iso", "expires_at_iso")
    @classmethod
    def _valid_iso(cls, value: str) -> str:
        parse_iso8601_utc(value)
        return value

    @model_validator(mode="after")
    def _valid_window(self) -> SignedGovernanceApproval:
        if parse_iso8601_utc(self.expires_at_iso) <= parse_iso8601_utc(
            self.issued_at_iso
        ):
            raise ValueError("expires_at_iso must be strictly after issued_at_iso")
        return self


def _unsigned_approval_payload(
    *,
    approval_id: str,
    principal_id: str,
    tenant_id: str,
    operation_id: str,
    intent_sha256: str,
    workflow_digest: str,
    approval_mode: ApprovalMode,
    issued_at_iso: str,
    expires_at_iso: str,
    key_id: str,
) -> dict[str, Any]:
    return {
        "schema_version": GOVERNANCE_APPROVAL_SCHEMA,
        "approval_id": approval_id.strip(),
        "principal_id": principal_id.strip(),
        "tenant_id": tenant_id.strip(),
        "operation_id": operation_id.strip(),
        "intent_sha256": intent_sha256.strip().lower(),
        "workflow_digest": workflow_digest.strip().lower(),
        "approval_mode": approval_mode,
        "issued_at_iso": issued_at_iso,
        "expires_at_iso": expires_at_iso,
        "key_id": key_id.strip(),
    }


def sign_governance_approval(
    private_key: Ed25519PrivateKey,
    *,
    approval_id: str,
    principal_id: str,
    tenant_id: str,
    operation_id: str,
    intent_sha256: str,
    workflow_digest: str,
    approval_mode: ApprovalMode = "intent_bound",
    issued_at_iso: str | None = None,
    expires_at_iso: str | None = None,
    ttl_seconds: int = 300,
    key_id: str = "approval-primary",
    now: datetime | None = None,
) -> SignedGovernanceApproval:
    """Create and Ed25519-sign a ``SignedGovernanceApproval``."""
    base_time = (now or _utc_now()).astimezone(timezone.utc)
    if issued_at_iso is None:
        issued_at_iso = _format_iso_utc(base_time)
    if expires_at_iso is None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be >= 1")
        expires_at_iso = _format_iso_utc(
            parse_iso8601_utc(issued_at_iso) + timedelta(seconds=ttl_seconds)
        )
    payload = _unsigned_approval_payload(
        approval_id=approval_id,
        principal_id=principal_id,
        tenant_id=tenant_id,
        operation_id=operation_id,
        intent_sha256=intent_sha256,
        workflow_digest=workflow_digest,
        approval_mode=approval_mode,
        issued_at_iso=issued_at_iso,
        expires_at_iso=expires_at_iso,
        key_id=key_id,
    )
    message = GOVERNANCE_APPROVAL_SIGNATURE_DOMAIN + canonical_json_bytes(payload)
    signature = private_key.sign(message)
    return SignedGovernanceApproval(
        approval_id=payload["approval_id"],
        principal_id=payload["principal_id"],
        tenant_id=payload["tenant_id"],
        operation_id=payload["operation_id"],
        intent_sha256=payload["intent_sha256"],
        workflow_digest=payload["workflow_digest"],
        approval_mode=payload["approval_mode"],
        issued_at_iso=payload["issued_at_iso"],
        expires_at_iso=payload["expires_at_iso"],
        key_id=payload["key_id"],
        signature_b64=base64.b64encode(signature).decode("ascii"),
    )


def verify_governance_approval(
    approval: SignedGovernanceApproval,
    trusted_public_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey],
    *,
    expected_tenant_id: str,
    expected_operation_id: str,
    expected_intent_sha256: str,
    expected_workflow_digest: str,
    now: datetime | None = None,
) -> SignedGovernanceApproval:
    """Verify signature, window, and exact 4-tuple binding of a human approval."""
    if not isinstance(approval, SignedGovernanceApproval):
        raise GovernanceApprovalVerificationError(
            "approval_invalid",
            "signed_approval must be a SignedGovernanceApproval instance",
        )
    if approval.tenant_id != expected_tenant_id.strip():
        raise GovernanceApprovalVerificationError(
            "approval_binding_mismatch",
            "approval tenant_id does not match operation tenant_id",
        )
    if approval.operation_id != expected_operation_id.strip():
        raise GovernanceApprovalVerificationError(
            "approval_binding_mismatch",
            "approval operation_id does not match operation_id",
        )
    if not hmac.compare_digest(
        approval.intent_sha256.lower(), expected_intent_sha256.strip().lower()
    ):
        raise GovernanceApprovalVerificationError(
            "approval_intent_digest_mismatch",
            "approval intent_sha256 does not match canonical intent digest",
        )
    if not hmac.compare_digest(
        approval.workflow_digest.lower(), expected_workflow_digest.strip().lower()
    ):
        raise GovernanceApprovalVerificationError(
            "approval_workflow_digest_mismatch",
            "approval workflow_digest does not match admitted Flow workflow digest",
        )

    current_time = (now or _utc_now()).astimezone(timezone.utc)
    if current_time < parse_iso8601_utc(approval.issued_at_iso):
        raise GovernanceApprovalVerificationError(
            "approval_not_yet_valid",
            "approval issued_at_iso is in the future",
        )
    if current_time >= parse_iso8601_utc(approval.expires_at_iso):
        raise GovernanceApprovalVerificationError(
            "approval_expired",
            "signed human approval has expired",
        )

    candidate_keys = _resolve_trusted_keys(trusted_public_keys, approval.key_id)
    if not candidate_keys:
        raise GovernanceApprovalVerificationError(
            "approval_untrusted_key",
            f"no trusted approval key matches key_id={approval.key_id!r}",
        )

    try:
        sig_bytes = base64.b64decode(
            approval.signature_b64.encode("ascii"), validate=True
        )
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise GovernanceApprovalVerificationError(
            "approval_invalid",
            "approval signature_b64 is not valid base64",
        ) from exc
    if len(sig_bytes) != 64:
        raise GovernanceApprovalVerificationError(
            "approval_invalid",
            "approval Ed25519 signature must be 64 bytes",
        )

    payload = _unsigned_approval_payload(
        approval_id=approval.approval_id,
        principal_id=approval.principal_id,
        tenant_id=approval.tenant_id,
        operation_id=approval.operation_id,
        intent_sha256=approval.intent_sha256,
        workflow_digest=approval.workflow_digest,
        approval_mode=approval.approval_mode,
        issued_at_iso=approval.issued_at_iso,
        expires_at_iso=approval.expires_at_iso,
        key_id=approval.key_id,
    )
    message = GOVERNANCE_APPROVAL_SIGNATURE_DOMAIN + canonical_json_bytes(payload)
    for pub_key in candidate_keys:
        try:
            pub_key.verify(sig_bytes, message)
            return approval
        except InvalidSignature:
            continue

    raise GovernanceApprovalVerificationError(
        "approval_signature_invalid",
        "approval Ed25519 signature verification failed",
    )


# ---------------------------------------------------------------------------
# 3. Pre-Delivery Governance Guard (implements Flow's DeliveryGuard protocol)
# ---------------------------------------------------------------------------


def _raise_delivery_guard_blocked(reason_code: str, detail: str) -> None:
    from openadapt_flow.runtime.delivery_guard import DeliveryGuardBlockedError

    raise DeliveryGuardBlockedError(reason_code, detail)


class WorkstationDeliveryGuard:
    """Concrete ``DeliveryGuard`` bridging OpenAdapt governance into Flow delivery.

    Evaluated immediately before each Flow backend input call via
    ``recheck_pending_delivery``. Checks panic stop, revocation, undeclared
    dialogs, ``WorkstationGuard``, and per-save human confirmation gates.
    """

    def __init__(
        self,
        *,
        workstation_guard: WorkstationGuard,
        approval_mode: ApprovalMode = "intent_bound",
        per_save_approval_step_ids: Iterable[str] = (),
        per_save_approver: Callable[[str, str, str], bool] | None = None,
        panic_stop_event: threading.Event | None = None,
        dialog_halt_probe: Callable[[], str | None] | None = None,
        revocation_probe: Callable[[], str | None] | None = None,
        target_origin: str | None = None,
        target_path: str | None = None,
        target_app: str | None = None,
        target_window_title: str | None = None,
    ) -> None:
        self._workstation_guard = workstation_guard
        self._approval_mode = approval_mode
        self._per_save_steps = frozenset(per_save_approval_step_ids)
        self._per_save_approver = per_save_approver
        self._panic_stop_event = panic_stop_event
        self._dialog_halt_probe = dialog_halt_probe
        self._revocation_probe = revocation_probe
        self._target_origin = target_origin
        self._target_path = target_path
        self._target_app = target_app
        self._target_window_title = target_window_title
        self.checked_steps: list[str] = []
        self.blocks: list[tuple[str, str]] = []
        self.per_save_prompts_triggered: list[str] = []

    def _veto(self, reason_code: str, detail: str) -> None:
        self.blocks.append((reason_code, detail))
        _raise_delivery_guard_blocked(reason_code, detail)

    def check_before_delivery(
        self,
        step_id: str,
        action_kind: str,
        target_summary: str,
    ) -> None:
        """Enforce all workstation, dialog, revocation, panic, and per-save gates."""
        self.checked_steps.append(step_id)

        if self._panic_stop_event is not None and self._panic_stop_event.is_set():
            self._veto("panic_stop_active", "operator panic stop is active")

        if self._revocation_probe is not None:
            revoked = self._revocation_probe()
            if revoked:
                self._veto("grant_revoked", str(revoked))

        if self._dialog_halt_probe is not None:
            dialog_reason = self._dialog_halt_probe()
            if dialog_reason:
                self._veto("undeclared_dialog_halt", str(dialog_reason))

        norm_kind = (action_kind or "").strip().lower()
        guard_kind = "read" if norm_kind in READ_ONLY_FLOW_ACTIONS else "mutation"
        decision = self._workstation_guard.check_pre_action(
            target_origin=self._target_origin,
            target_path=self._target_path,
            target_app=self._target_app,
            target_window_title=self._target_window_title,
            action_kind=guard_kind,
        )
        if not decision.allowed:
            self._veto(decision.reason_code, decision.detail)

        # Founder decision: intent-bound approval authorizes ordinary writes
        # without a second prompt at Save time, while any step explicitly marked
        # requires_per_save_approval=True (or risk_review_required=True) still
        # pauses for fresh human confirmation.
        requires_prompt = step_id in self._per_save_steps or (
            self._approval_mode == "per_save" and guard_kind == "mutation"
        )
        if requires_prompt:
            self.per_save_prompts_triggered.append(step_id)
            if self._per_save_approver is None:
                self._veto(
                    "per_save_approval_required",
                    f"step {step_id!r} requires fresh per-save human confirmation",
                )
            approved = bool(
                self._per_save_approver(step_id, action_kind, target_summary)
            )
            if not approved:
                self._veto(
                    "per_save_approval_denied",
                    f"operator declined per-save confirmation for step {step_id!r}",
                )


# ---------------------------------------------------------------------------
# 4. Flow Execution Outcome & Unified Governance Shell
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FlowExecutionOutcome:
    """Normalized execution result returned by a Flow runner or canonical Replayer."""

    completed: bool
    delivery_attempted: bool | None
    verified_readback: bool
    halted: bool = False
    halt_reason: str = ""
    step_results: tuple[dict[str, Any], ...] = ()
    raw_report: Any = None


@dataclass(frozen=True)
class GovernanceRunResult:
    """Structured result of one governed Flow workflow execution."""

    status: Literal["confirmed", "blocked_policy", "rejected", "needs_reconciliation"]
    receipt: CapabilityReceipt
    journal_record: DispatchRecord | None
    admission: WorkflowAdmissionResult | None
    delivery_guard_blocks: tuple[tuple[str, str], ...] = ()
    per_save_prompts_triggered: tuple[str, ...] = ()
    detail: str = ""


def run_canonical_flow_replayer(
    workflow: Any,
    delivery_guard: WorkstationDeliveryGuard,
    params: Mapping[str, Any],
    *,
    backend: Any,
) -> FlowExecutionOutcome:
    """Execute ``workflow`` via canonical Flow ``Replayer`` with ``delivery_guard`` attached."""
    from openadapt_flow.runtime.human_yield import HumanYieldMonitor
    from openadapt_flow.runtime.replayer import Replayer

    monitor = HumanYieldMonitor(delivery_guard=delivery_guard)
    replayer = Replayer(backend=backend, yield_monitor=monitor)
    report = replayer.run(workflow, params=dict(params))

    step_results = tuple(
        {
            "step_id": r.step_id,
            "ok": r.ok,
            "safety_halt": r.safety_halt,
            "failure_category": r.failure_category,
            "delivery_attempted": r.delivery_attempted,
            "effect_verified": r.effect_verified,
        }
        for r in getattr(report, "results", ())
    )
    attempted_true = False
    attempted_false_count = 0
    halted_step_reason = ""
    unverified_effect = False
    for r in step_results:
        if r["delivery_attempted"] is True:
            attempted_true = True
        elif r["delivery_attempted"] is False:
            attempted_false_count += 1
        if r["safety_halt"] and not halted_step_reason:
            halted_step_reason = str(r["failure_category"] or "safety_halt")
        if r["effect_verified"] is False:
            unverified_effect = True

    if attempted_true:
        delivery_attempted: bool | None = True
    elif step_results and attempted_false_count == len(step_results):
        delivery_attempted = False
    elif not step_results and getattr(report, "halt", None) is not None:
        delivery_attempted = False
    else:
        delivery_attempted = None

    report_halt = getattr(report, "halt", None)
    halted = bool(report_halt is not None or halted_step_reason)
    halt_reason = halted_step_reason
    if not halt_reason and report_halt is not None:
        halt_reason = str(getattr(report_halt, "reason", "flow_halted"))

    completed = bool(getattr(report, "success", False)) and not halted
    verified_readback = completed and not unverified_effect
    return FlowExecutionOutcome(
        completed=completed,
        delivery_attempted=delivery_attempted,
        verified_readback=verified_readback,
        halted=halted,
        halt_reason=halt_reason,
        step_results=step_results,
        raw_report=report,
    )


class FlowGovernanceShell:
    """Unified Governance Shell wrapping canonical Flow execution."""

    def __init__(
        self,
        *,
        dispatch_journal: DispatchJournal,
        signing_key: Ed25519PrivateKey | None = None,
        owner_boot_id: str | None = None,
        lease_epoch: int = 1,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.dispatch_journal = dispatch_journal
        self.signing_key = signing_key or Ed25519PrivateKey.generate()
        self.owner_boot_id = owner_boot_id or generate_boot_id()
        self.lease_epoch = lease_epoch
        self._clock = clock
        # Sweep stale DISPATCHING holds from prior crashed boots immediately on startup.
        self.swept_stale_dispatches: tuple[DispatchRecord, ...] = tuple(
            self.dispatch_journal.sweep_stale_dispatches(self.owner_boot_id)
        )

    def _sign_receipt(
        self,
        *,
        status: str,
        contract_id: str,
        contract_version: str,
        entity_id: str,
        operation_id: str,
        intent_sha256: str,
        principal_id: str,
        approval_nonce: str,
        ed25519_verified: bool,
        latency_ms: float,
        detail: str,
        verified_at: str = "",
    ) -> CapabilityReceipt:
        issued_at = _utc_now_iso()
        unsigned = {
            "status": status,
            "contract_id": contract_id,
            "contract_version": contract_version,
            "entity_id": entity_id,
            "actuator_id": "openadapt-flow-replayer",
            "actuator_kind": "flow_replayer",
            "cost_usd": 0.0,
            "latency_ms": round(float(latency_ms), 2),
            "ed25519_verified": bool(ed25519_verified),
            "detail": detail,
            "operation_id": operation_id,
            "intent_sha256": intent_sha256,
            "principal_id": principal_id,
            "approval_nonce": approval_nonce,
            "issued_at": issued_at,
            "verified_at": verified_at,
        }
        canonical = _receipt_signing_body(unsigned)
        receipt_sha256 = hashlib.sha256(canonical).hexdigest()
        sig = self.signing_key.sign(CAPABILITY_RECEIPT_DOMAIN + canonical)
        return CapabilityReceipt(
            status=status,
            contract_id=contract_id,
            contract_version=contract_version,
            entity_id=entity_id,
            actuator_id="openadapt-flow-replayer",
            actuator_kind="flow_replayer",
            cost_usd=0.0,
            latency_ms=unsigned["latency_ms"],
            ed25519_verified=bool(ed25519_verified),
            receipt_sha256=receipt_sha256,
            receipt_signature_b64=base64.b64encode(sig).decode("ascii"),
            detail=detail,
            operation_id=operation_id,
            intent_sha256=intent_sha256,
            principal_id=principal_id,
            approval_nonce=approval_nonce,
            issued_at=issued_at,
            verified_at=verified_at,
        )

    def execute_governed_workflow(
        self,
        *,
        workflow: Any,
        tenant_id: str,
        entity_id: str,
        operation_id: str,
        intent: Mapping[str, Any],
        pre_state_sha256: str,
        expected_post_state_sha256: str,
        workstation_profile: WorkstationProfile,
        workstation_guard: WorkstationGuard,
        device_grant: SignedDeviceGrant | None,
        trusted_device_grant_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey],
        signed_approval: SignedGovernanceApproval | None,
        trusted_approval_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey],
        allowed_surfaces: Iterable[str] | None = None,
        read_only: bool = False,
        flow_runner: Callable[
            [Any, WorkstationDeliveryGuard, Mapping[str, Any]], FlowExecutionOutcome
        ]
        | None = None,
        flow_backend: Any = None,
        independent_readback: Callable[[FlowExecutionOutcome], bool] | None = None,
        staged_cart_plan: StagedCartPlan | None = None,
        staged_cart_readback_provider: Callable[
            [FlowExecutionOutcome], tuple[Sequence[str | Mapping[str, Any]], str]
        ]
        | None = None,
        disposition_session: DispositionSession | None = None,
        per_save_approver: Callable[[str, str, str], bool] | None = None,
        panic_stop_event: threading.Event | None = None,
        dialog_halt_probe: Callable[[], str | None] | None = None,
        revocation_probe: Callable[[], str | None] | None = None,
        target_origin: str | None = None,
        target_path: str | None = None,
        target_app: str | None = None,
        target_window_title: str | None = None,
        contract_version: str = "1.0.0",
    ) -> GovernanceRunResult:
        """Govern and execute a canonical Flow ``Workflow`` end-to-end."""
        t0 = time.perf_counter()
        intent_dict = dict(intent)
        intent_sha256 = compute_intent_sha256(intent_dict)
        now = self._clock()
        workflow_name = str(getattr(workflow, "name", "") or "unknown_workflow")
        principal_id = ""
        approval_nonce = ""
        ed25519_verified = False

        def _elapsed_ms() -> float:
            return round((time.perf_counter() - t0) * 1000.0, 2)

        def _fail_before_hold(
            reason_code: str,
            detail: str,
            admission: WorkflowAdmissionResult | None = None,
        ) -> GovernanceRunResult:
            receipt = self._sign_receipt(
                status="blocked_policy",
                contract_id=admission.workflow_name if admission else workflow_name,
                contract_version=contract_version,
                entity_id=entity_id,
                operation_id=operation_id,
                intent_sha256=intent_sha256,
                principal_id=principal_id,
                approval_nonce=approval_nonce,
                ed25519_verified=False,
                latency_ms=_elapsed_ms(),
                detail=f"{reason_code}: {detail}",
            )
            return GovernanceRunResult(
                status="blocked_policy",
                receipt=receipt,
                journal_record=None,
                admission=admission,
                detail=f"{reason_code}: {detail}",
            )

        # 1. Admit canonical Flow Workflow BEFORE any hold or dispatch.
        try:
            admission = admit_flow_workflow(
                workflow,
                allowed_surfaces=allowed_surfaces,
                read_only=read_only,
            )
        except WorkflowAdmissionError as exc:
            return _fail_before_hold(exc.reason_code, exc.detail)

        # 1b. Enforce optional disposition_session finalization gate and
        # runner-owned staged_cart_readback_provider requirement BEFORE any hold.
        if disposition_session is not None:
            can_fin, blocking_reasons = disposition_session.can_finalize()
            if not can_fin:
                return _fail_before_hold(
                    "disposition_incomplete",
                    "; ".join(blocking_reasons) or "disposition session not finalized",
                    admission,
                )

        if staged_cart_plan is not None and not callable(staged_cart_readback_provider):
            return _fail_before_hold(
                "staged_cart_readback_provider_missing",
                "staged_cart_plan requires a runner-owned staged_cart_readback_provider",
                admission,
            )

        # 2. Verify WorkstationProfile mode & WorkstationGuard pre-action invariants.
        if not isinstance(workstation_profile, WorkstationProfile):
            return _fail_before_hold(
                "workstation_profile_invalid",
                "workstation_profile must be a WorkstationProfile instance",
                admission,
            )
        if (
            admission.has_mutations
            and workstation_profile.mode == WorkstationMode.RECORD
        ):
            return _fail_before_hold(
                "workstation_mode_forbidden",
                "RECORD workstation mode cannot execute mutating workflows",
                admission,
            )

        pre_decision = workstation_guard.check_pre_action(
            target_origin=target_origin,
            target_path=target_path,
            target_app=target_app,
            target_window_title=target_window_title,
            action_kind="read" if not admission.has_mutations else "mutation",
        )
        if not pre_decision.allowed:
            return _fail_before_hold(
                pre_decision.reason_code, pre_decision.detail, admission
            )

        # 3. Verify SignedDeviceGrant (mandatory for mutating workflows or if supplied).
        if admission.has_mutations or device_grant is not None:
            if device_grant is None:
                return _fail_before_hold(
                    "device_grant_missing",
                    "mutating workflow requires a SignedDeviceGrant",
                    admission,
                )
            try:
                verify_device_grant(
                    device_grant,
                    trusted_device_grant_keys,
                    expected_tenant_id=tenant_id,
                    expected_operation_id=operation_id,
                    expected_intent_sha256=intent_sha256,
                    now=now,
                )
            except DeviceGrantVerificationError as exc:
                return _fail_before_hold(exc.reason_code, exc.detail, admission)

        # 4. Verify SignedGovernanceApproval bound to (tenant, operation, intent, workflow).
        approval_mode: ApprovalMode = "intent_bound"
        if admission.has_mutations or signed_approval is not None:
            if signed_approval is None:
                return _fail_before_hold(
                    "approval_missing",
                    "mutating workflow requires a SignedGovernanceApproval",
                    admission,
                )
            try:
                verified_approval = verify_governance_approval(
                    signed_approval,
                    trusted_approval_keys,
                    expected_tenant_id=tenant_id,
                    expected_operation_id=operation_id,
                    expected_intent_sha256=intent_sha256,
                    expected_workflow_digest=admission.workflow_digest,
                    now=now,
                )
            except GovernanceApprovalVerificationError as exc:
                return _fail_before_hold(exc.reason_code, exc.detail, admission)
            principal_id = verified_approval.principal_id
            approval_nonce = verified_approval.approval_id
            approval_mode = verified_approval.approval_mode
            ed25519_verified = True

        # 5. Atomically reserve entity hold in DispatchJournal (mutating workflows).
        journal_record: DispatchRecord | None = None
        if admission.has_mutations:
            try:
                journal_record = self.dispatch_journal.begin_dispatch(
                    operation_id=operation_id,
                    tenant_id=tenant_id,
                    entity_id=entity_id,
                    secondary_entity_id=admission.workflow_name,
                    intent_sha256=intent_sha256,
                    pre_state_sha256=pre_state_sha256,
                    expected_post_state_sha256=expected_post_state_sha256,
                    owner_boot_id=self.owner_boot_id,
                    lease_epoch=self.lease_epoch,
                )
            except (EntityHoldActiveError, DuplicateOperationError) as exc:
                receipt = self._sign_receipt(
                    status="needs_reconciliation",
                    contract_id=admission.workflow_name,
                    contract_version=contract_version,
                    entity_id=entity_id,
                    operation_id=operation_id,
                    intent_sha256=intent_sha256,
                    principal_id=principal_id,
                    approval_nonce=approval_nonce,
                    ed25519_verified=ed25519_verified,
                    latency_ms=_elapsed_ms(),
                    detail=f"{exc.reason_code}: {exc.detail}",
                )
                active_rec = getattr(exc, "active_hold", None) or getattr(
                    exc, "existing_record", None
                )
                return GovernanceRunResult(
                    status="needs_reconciliation",
                    receipt=receipt,
                    journal_record=active_rec,
                    admission=admission,
                    detail=f"{exc.reason_code}: {exc.detail}",
                )

        # 6. Execute canonical Flow workflow with WorkstationDeliveryGuard attached.
        delivery_guard = WorkstationDeliveryGuard(
            workstation_guard=workstation_guard,
            approval_mode=approval_mode,
            per_save_approval_step_ids=admission.per_save_approval_step_ids,
            per_save_approver=per_save_approver,
            panic_stop_event=panic_stop_event,
            dialog_halt_probe=dialog_halt_probe,
            revocation_probe=revocation_probe,
            target_origin=target_origin,
            target_path=target_path,
            target_app=target_app,
            target_window_title=target_window_title,
        )

        try:
            if flow_runner is not None:
                outcome = flow_runner(workflow, delivery_guard, intent_dict)
            else:
                if flow_backend is None:
                    raise RuntimeError(
                        "flow_backend is required when no custom flow_runner is provided"
                    )
                outcome = run_canonical_flow_replayer(
                    workflow,
                    delivery_guard,
                    intent_dict,
                    backend=flow_backend,
                )
        except (
            KeyError,
            LookupError,
            OSError,
            RuntimeError,
            TimeoutError,
            TypeError,
            ValueError,
        ) as exc:
            from openadapt_flow.runtime.delivery_guard import DeliveryGuardBlockedError

            cause = exc.__cause__ if exc.__cause__ is not None else exc
            if isinstance(cause, DeliveryGuardBlockedError):
                reason = f"{cause.reason_code}: {cause.detail}".strip(": ")
            else:
                reason = f"flow_execution_exception:{type(exc).__name__}"

            settled_rec: DispatchRecord | None = journal_record
            if journal_record is not None:
                settled_rec = self.dispatch_journal.mark_uncertain(
                    operation_id, reason=reason
                )
            receipt = self._sign_receipt(
                status="needs_reconciliation",
                contract_id=admission.workflow_name,
                contract_version=contract_version,
                entity_id=entity_id,
                operation_id=operation_id,
                intent_sha256=intent_sha256,
                principal_id=principal_id,
                approval_nonce=approval_nonce,
                ed25519_verified=ed25519_verified,
                latency_ms=_elapsed_ms(),
                detail=reason,
            )
            return GovernanceRunResult(
                status="needs_reconciliation",
                receipt=receipt,
                journal_record=settled_rec,
                admission=admission,
                delivery_guard_blocks=tuple(delivery_guard.blocks),
                per_save_prompts_triggered=tuple(
                    delivery_guard.per_save_prompts_triggered
                ),
                detail=reason,
            )

        # 7. Settle DispatchJournal based on authoritative outcome & readback.
        # Case A: Flow proves NO input was attempted -> SETTLED_REJECTED.
        if outcome.delivery_attempted is False and (
            outcome.halted or not outcome.completed
        ):
            reason = outcome.halt_reason or (
                delivery_guard.blocks[-1][0]
                if delivery_guard.blocks
                else "pre_delivery_refused"
            )
            receipt = self._sign_receipt(
                status="rejected",
                contract_id=admission.workflow_name,
                contract_version=contract_version,
                entity_id=entity_id,
                operation_id=operation_id,
                intent_sha256=intent_sha256,
                principal_id=principal_id,
                approval_nonce=approval_nonce,
                ed25519_verified=ed25519_verified,
                latency_ms=_elapsed_ms(),
                detail=reason,
            )
            settled_rec = journal_record
            if journal_record is not None:
                settled_rec = self.dispatch_journal.settle_terminal(
                    operation_id,
                    confirmed=False,
                    receipt_sha256=receipt.receipt_sha256,
                )
            return GovernanceRunResult(
                status="rejected",
                receipt=receipt,
                journal_record=settled_rec,
                admission=admission,
                delivery_guard_blocks=tuple(delivery_guard.blocks),
                per_save_prompts_triggered=tuple(
                    delivery_guard.per_save_prompts_triggered
                ),
                detail=reason,
            )

        # Case B: Completed cleanly AND readback verified -> SETTLED_CONFIRMED.
        readback_ok = False
        readback_error = ""
        if outcome.completed and not outcome.halted:
            if staged_cart_plan is not None:
                try:
                    assert staged_cart_readback_provider is not None
                    observed_items, observed_status = staged_cart_readback_provider(
                        outcome
                    )
                    cart_check = verify_staged_cart_readback(
                        staged_cart_plan, observed_items, observed_status
                    )
                    if cart_check.verified:
                        readback_ok = True
                    else:
                        readback_ok = False
                        readback_error = (
                            f"staged_cart_{cart_check.status}:{cart_check.reason_code}"
                        )
                except (
                    OSError,
                    RuntimeError,
                    TimeoutError,
                    TypeError,
                    ValueError,
                ) as exc:
                    readback_ok = False
                    readback_error = f"staged_cart_readback_error:{type(exc).__name__}"

            if independent_readback is not None and not readback_error:
                try:
                    ind_ok = bool(independent_readback(outcome))
                    readback_ok = (
                        ind_ok if staged_cart_plan is None else (readback_ok and ind_ok)
                    )
                except (
                    OSError,
                    RuntimeError,
                    TimeoutError,
                    TypeError,
                    ValueError,
                ) as exc:
                    readback_ok = False
                    readback_error = f"readback_error:{type(exc).__name__}"
            elif staged_cart_plan is None:
                readback_ok = bool(outcome.verified_readback)

        if outcome.completed and not outcome.halted and readback_ok:
            receipt = self._sign_receipt(
                status="confirmed",
                contract_id=admission.workflow_name,
                contract_version=contract_version,
                entity_id=entity_id,
                operation_id=operation_id,
                intent_sha256=intent_sha256,
                principal_id=principal_id,
                approval_nonce=approval_nonce,
                ed25519_verified=ed25519_verified,
                latency_ms=_elapsed_ms(),
                detail="flow_confirmed_with_verified_readback",
                verified_at=_utc_now_iso(),
            )
            settled_rec = journal_record
            if journal_record is not None:
                settled_rec = self.dispatch_journal.settle_terminal(
                    operation_id,
                    confirmed=True,
                    receipt_sha256=receipt.receipt_sha256,
                )
            return GovernanceRunResult(
                status="confirmed",
                receipt=receipt,
                journal_record=settled_rec,
                admission=admission,
                delivery_guard_blocks=tuple(delivery_guard.blocks),
                per_save_prompts_triggered=tuple(
                    delivery_guard.per_save_prompts_triggered
                ),
                detail="confirmed",
            )

        # Case C: Everything else (post-dispatch halt, timeout, unverified readback)
        # -> UNCERTAIN_HELD (entity hold stays LOCKED until reconciled).
        reason = (
            readback_error
            or outcome.halt_reason
            or (
                delivery_guard.blocks[-1][0]
                if delivery_guard.blocks
                else "unverified_post_dispatch_outcome"
            )
        )
        settled_rec = journal_record
        if (
            journal_record is not None
            and journal_record.phase == JournalPhase.DISPATCHING
        ):
            settled_rec = self.dispatch_journal.mark_uncertain(
                operation_id, reason=reason
            )
        receipt = self._sign_receipt(
            status="needs_reconciliation",
            contract_id=admission.workflow_name,
            contract_version=contract_version,
            entity_id=entity_id,
            operation_id=operation_id,
            intent_sha256=intent_sha256,
            principal_id=principal_id,
            approval_nonce=approval_nonce,
            ed25519_verified=ed25519_verified,
            latency_ms=_elapsed_ms(),
            detail=reason,
        )
        return GovernanceRunResult(
            status="needs_reconciliation",
            receipt=receipt,
            journal_record=settled_rec,
            admission=admission,
            delivery_guard_blocks=tuple(delivery_guard.blocks),
            per_save_prompts_triggered=tuple(delivery_guard.per_save_prompts_triggered),
            detail=reason,
        )


__all__ = [
    "ADMITTED_FLOW_ACTIONS",
    "ApprovalMode",
    "FlowExecutionOutcome",
    "FlowGovernanceShell",
    "GOVERNANCE_APPROVAL_SCHEMA",
    "GOVERNANCE_APPROVAL_SIGNATURE_DOMAIN",
    "GovernanceApprovalVerificationError",
    "GovernanceRunResult",
    "READ_ONLY_FLOW_ACTIONS",
    "SignedGovernanceApproval",
    "WorkflowAdmissionError",
    "WorkflowAdmissionResult",
    "WorkstationDeliveryGuard",
    "admit_flow_workflow",
    "compute_workflow_digest",
    "run_canonical_flow_replayer",
    "sign_governance_approval",
    "verify_governance_approval",
]
