"""Domain-agnostic runtime executor for Signed WorkflowPacks over Flow IR.

Executes bounded reads and confirmed writes defined by signed ``WorkflowPack``
envelopes wrapping Flow IR bundles on top of ``WorkstationProfile``,
``WorkstationGuard``, ``PolicyGate``, ``WorkstationControlRuntime``, and
``CapabilityRuntime`` with zero vertical-specific workstation code.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from openadapt.capability_actuators import (
    ActuatorKind,
    ActuatorOutcome,
    CapabilityReceipt,
)
from openadapt.capability_runtime import (
    CapabilityContract,
    CapabilityRiskClass,
    CapabilityRuntime,
    PolicyGate,
    ProposedAction,
)
from openadapt.collection_disposition import DispositionSession
from openadapt.desktop_native_adapter import (
    ActionRiskAssessment,
    ActionRiskClass,
    ActionRiskClassifier,
)
from openadapt.device_grant import (
    DeviceGrantVerificationError,
    SignedDeviceGrant,
    sign_device_grant,
    verify_device_grant,
)
from openadapt.dialog_guard import DialogGuard
from openadapt.dispatch_journal import (
    DispatchJournal,
    DuplicateOperationError,
    EntityHoldActiveError,
    generate_boot_id,
)
from openadapt.staged_cart import (
    CartReadbackResult,
    StagedCartPlan,
    verify_staged_cart_readback,
)
from openadapt.surface_drivers import (
    InMemorySurfaceDriver,
    PlaywrightSurfaceDriver,
    SurfaceDriver,
    SurfaceDriverError,
    _call_driver,
)
from openadapt.workflow_pack import (
    DEFAULT_MAX_READ_CHARS,
    FlowOperationContract,
    PackWatermarkStore,
    SignedWorkflowPack,
    WorkflowPack,
    WorkflowPackVerificationError,
    compute_pack_sha256,
    compute_text_sha256,
    verify_workflow_pack,
)
from openadapt.workflow_pack_steps import (
    _MUTATING_ACTIONS,
    _compute_real_expected_post_state_sha256,
    _compute_real_pre_state_sha256,
    _decode_and_extract_steps,
    _entity_id_matches,
    _param_str,
    _resolve_readback_path,
    _step_val,
    _validate_json_params,
)
from openadapt.workstation_control import ControlChannelError, WorkstationControlRuntime
from openadapt.workstation_guard import (
    WorkstationGuard,
    _normalize_origin,
    _path_matches_prefix,
    _validate_target_path,
)
from openadapt.workstation_profile import (
    ProfileVerificationError,
    SignedWorkstationProfile,
    WorkstationProfile,
    canonical_json_bytes,
    verify_workstation_profile,
)
from openadapt.wrap_sdk import WrapBlockedError

ExecutionStatus = Literal[
    "completed", "paused", "blocked", "failed", "needs_reconciliation"
]

_PAUSE_GUARD_CODES: frozenset[str] = frozenset(
    {
        "human_takeover_hold",
        "human_takeover_abort",
        "screen_locked",
        "screen_lock_probe_missing",
        "screen_lock_probe_error",
        "clock_jump_hold",
        "outside_work_window",
        "microphone_active",
        "microphone_probe_missing",
        "microphone_probe_error",
        "microphone_probe_invalid",
    }
)
_RECEIPT_STATUS_MAP: dict[str, ExecutionStatus] = {
    "confirmed": "completed",
    "blocked_policy": "blocked",
    "blocked_precondition": "blocked",
    "needs_reconciliation": "needs_reconciliation",
}
_ACTUATOR_ID = "workflow_pack_flow_driver"


class _PackAbort(Exception):
    """Internal control-flow exception converting early rejections to PackExecutionResult."""

    def __init__(self, result: PackExecutionResult) -> None:
        super().__init__(result.reason_code)
        self.result = result


@dataclass(frozen=True)
class PackExecutionResult:
    """Structured outcome of a WorkflowPack read or confirmed-write execution."""

    status: ExecutionStatus
    reason_code: str
    detail: str = ""
    operation_name: str = ""
    pack_id: str = ""
    pack_sha256: str = ""
    flow_bundle_sha256: str = ""
    verification_provenance: str = ""
    reads: dict[str, str] = field(default_factory=dict)
    receipt: CapabilityReceipt | None = None
    steps_executed: tuple[str, ...] = ()
    staged_cart_readback: CartReadbackResult | None = None
    readback_evidence_tier: str = ""


def _build_operation_action_policy(
    operation: FlowOperationContract,
) -> Callable[[ProposedAction], ActionRiskAssessment]:
    allowed = frozenset(lbl.strip().casefold() for lbl in operation.safe_action_labels)

    def _policy(action: ProposedAction) -> ActionRiskAssessment:
        base = ActionRiskClassifier.classify(action.target_label)
        if base.risk_class in (
            ActionRiskClass.NEVER_AUTO_ATTESTATION,
            ActionRiskClass.IRREVERSIBLE_DESTRUCTIVE,
        ):
            return base
        if action.kind == "write_text":
            return ActionRiskAssessment(
                ActionRiskClass.SAFE_DRAFT,
                ("pack_fill",),
                True,
                "Bounded field write permitted.",
            )
        if action.kind == "click":
            if base.risk_class == ActionRiskClass.RISKY_CONFIRM:
                return base
            if action.target_label.strip().casefold() in allowed:
                return ActionRiskAssessment(
                    ActionRiskClass.SAFE_DRAFT,
                    ("pack_safe_action_label",),
                    True,
                    f"Live label {action.target_label!r} matched safe_action_labels.",
                )
            return ActionRiskAssessment(
                ActionRiskClass.RISKY_CONFIRM,
                ("unlisted_action_label",),
                False,
                f"Live label {action.target_label!r} not in safe_action_labels.",
            )
        if action.kind == "navigate":
            return ActionRiskAssessment(
                ActionRiskClass.SAFE_READ,
                ("pack_navigate",),
                True,
                "Navigation permitted.",
            )
        return ActionRiskAssessment(
            ActionRiskClass.RISKY_CONFIRM,
            ("unsupported_action_kind",),
            False,
            "Unsupported kind.",
        )

    return _policy


def build_workflow_contract(
    pack: WorkflowPack, operation: FlowOperationContract
) -> CapabilityContract:
    """Build the deterministic CapabilityContract for a FlowOperationContract."""
    is_mut = operation.action_kind == "mutation"
    return CapabilityContract(
        capability_id=f"workflow_pack:{pack.pack_id}:{operation.operation_name}",
        version=f"serial-{pack.serial}",
        risk_class=CapabilityRiskClass.HIGH_RISK_WRITE
        if is_mut
        else CapabilityRiskClass.READ_ONLY,
        require_signed_approval=is_mut,
        require_independent_verification=is_mut,
        action_policy=_build_operation_action_policy(operation),
    )


def build_workflow_intent(
    *,
    tenant_id: str,
    entity_id: str,
    pack_id: str,
    pack_serial: int,
    pack_sha256: str,
    flow_bundle_sha256: str,
    operation_name: str,
    request_id: str,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the canonical intent dict cryptographically bound to a human approval."""
    return {
        "tenant_id": tenant_id,
        "entity_id": entity_id,
        "pack_id": pack_id,
        "pack_serial": int(pack_serial),
        "pack_sha256": pack_sha256,
        "flow_bundle_sha256": flow_bundle_sha256,
        "operation_name": operation_name,
        "request_id": request_id,
        "params": dict(params),
    }


@dataclass
class _RunContext:
    operation: FlowOperationContract
    params: Mapping[str, Any]
    driver: SurfaceDriver
    guards: tuple[WorkstationGuard, ...]
    control_runtime: WorkstationControlRuntime | None
    abort_event: threading.Event
    steps_executed: list[str]
    reads: dict[str, str]
    mutating_steps: tuple[dict[str, Any], ...] = ()
    dialog_guard: DialogGuard | None = None
    staged_cart_readback: CartReadbackResult | None = None


def _enforce_scope(
    ctx: _RunContext, action_kind: str, path_override: str | None = None
) -> None:
    if ctx.dialog_guard is not None:
        ctx.dialog_guard.assert_clear()
    if ctx.control_runtime is not None and ctx.control_runtime.panic_latched:
        ctx.abort_event.set()
        raise WrapBlockedError(
            "Workstation panic_stop is latched.", code="panic_stop_abort"
        )
    op = ctx.operation
    if _call_driver(ctx.driver.surface_kind) not in op.target_surfaces:
        raise WrapBlockedError(
            "Surface not in target_surfaces", code="operation_surface_not_allowed"
        )
    origin = _call_driver(ctx.driver.current_origin)
    path = (
        _call_driver(ctx.driver.current_path)
        if path_override is None
        else path_override
    )
    app = _call_driver(ctx.driver.current_app)
    title = _call_driver(ctx.driver.current_window_title)
    for guard in ctx.guards:
        dec = guard.check_pre_action(
            target_origin=origin,
            target_path=path,
            target_app=app,
            target_window_title=title,
            action_kind=action_kind,
        )
        if not dec.allowed:
            code = (
                "human_takeover_abort"
                if dec.reason_code == "human_takeover_hold"
                else dec.reason_code
            )
            raise WrapBlockedError(dec.detail, code=code)
    if op.allowed_origins:
        norm = _normalize_origin(origin)
        allowed = {
            n for raw in op.allowed_origins if (n := _normalize_origin(raw)) is not None
        }
        if norm is None or norm not in allowed:
            raise WrapBlockedError(
                "Origin not in operation allowed_origins",
                code="operation_origin_not_allowed",
            )
    if op.allowed_path_prefixes:
        ok, norm_path = _validate_target_path(path)
        if not ok:
            raise WrapBlockedError(norm_path, code="path_traversal_rejected")
        if not any(
            _path_matches_prefix(norm_path, p) for p in op.allowed_path_prefixes
        ):
            raise WrapBlockedError(
                "Path outside operation allowed_path_prefixes",
                code="operation_path_not_allowed",
            )
    if op.allowed_apps and (
        app is None
        or app.strip().casefold() not in {e.strip().casefold() for e in op.allowed_apps}
    ):
        raise WrapBlockedError(
            "App not in operation allowed_apps", code="operation_app_not_allowed"
        )


def _run_non_mutating_step(ctx: _RunContext, step: Mapping[str, Any]) -> None:
    act = step["action"]
    mc = int(step.get("max_chars", DEFAULT_MAX_READ_CHARS))
    if act == "navigate":
        ok, norm = _validate_target_path(
            _step_val(step, ctx.params, "path_param", "path")
        )
        if not ok:
            raise WrapBlockedError(norm, code="path_traversal_rejected")
        _call_driver(ctx.driver.navigate, norm)
    elif act == "assert_origin":
        exp = _normalize_origin(
            _step_val(step, ctx.params, "expected_param", "expected")
        )
        if (
            exp is None
            or _normalize_origin(_call_driver(ctx.driver.current_origin)) != exp
        ):
            raise WrapBlockedError("Origin mismatch", code="origin_mismatch")
    elif act == "assert_text":
        sel = str(step.get("selector") or "")
        exp = _step_val(step, ctx.params, "expected_param", "expected")
        actual = _call_driver(ctx.driver.read_text, sel, max_chars=mc)
        if not (exp in actual if step.get("contains") else actual == exp):
            raise WrapBlockedError(
                f"Text mismatch at {sel!r}", code="identity_mismatch"
            )
    elif act == "assert_digest":
        sel = str(step.get("selector") or "")
        exp = _step_val(step, ctx.params, "expected_param", "expected").strip().lower()
        if (
            compute_text_sha256(_call_driver(ctx.driver.read_text, sel, max_chars=mc))
            != exp
        ):
            raise WrapBlockedError(
                f"Digest mismatch at {sel!r}", code="prior_state_digest_mismatch"
            )
    elif act == "assert_state":
        sel = str(step.get("selector") or "")
        live = _call_driver(ctx.driver.read_text, sel, max_chars=mc).strip()
        if step.get("forbidden") is not None and live == str(step["forbidden"]):
            raise WrapBlockedError(
                f"Forbidden state {live!r}", code="forbidden_field_state"
            )
        if step.get("expected_param") is not None or step.get("expected") is not None:
            exp = _step_val(step, ctx.params, "expected_param", "expected").strip()
            if live != exp:
                raise WrapBlockedError(
                    f"State {live!r} != {exp!r}", code="field_state_mismatch"
                )
    elif act == "read_fields":
        sels = step.get("selectors")
        if not isinstance(sels, Mapping) or not sels:
            raise WrapBlockedError(
                "read_fields requires selectors", code="invalid_step_config"
            )
        for key, sel in sels.items():
            ctx.reads[str(key)] = _call_driver(
                ctx.driver.read_text, str(sel), max_chars=mc
            )
    else:
        raise WrapBlockedError(
            f"Unsupported non-mutating action: {act!r}", code="unsupported_flow_action"
        )


class _WorkflowPackActuator:
    """Internal Actuator routing Flow IR mutations through CapabilityRuntime."""

    actuator_id: str = _ACTUATOR_ID
    kind: ActuatorKind = ActuatorKind.COMPILED_CACHE

    def __init__(self) -> None:
        self._local = threading.local()

    def set_context(self, ctx: _RunContext | None) -> None:
        self._local.ctx = ctx

    def supports(self, contract_id: str) -> bool:
        return contract_id.startswith("workflow_pack:")

    def execute(
        self,
        contract: CapabilityContract,
        intent: dict[str, Any],
        *,
        policy_gate: PolicyGate,
    ) -> ActuatorOutcome:
        _ = (contract, intent)
        ctx: _RunContext | None = getattr(self._local, "ctx", None)
        if ctx is None:
            raise WrapBlockedError(
                "No active execution context.", code="missing_execution_context"
            )
        for step in ctx.mutating_steps:
            _enforce_scope(ctx, "mutation")
            if ctx.dialog_guard is not None:
                ctx.dialog_guard.assert_clear()
            act = step["action"]
            if act == "fill":
                sel = str(step.get("selector") or "")
                val = _param_str(ctx.params, str(step.get("value_param") or ""))
                policy_gate.check_action(
                    ProposedAction(
                        kind="write_text",
                        target_label=f"fill:{sel}",
                        payload={"selector": sel},
                    )
                )
                _call_driver(ctx.driver.fill_text, sel, val)
            elif act == "click":
                sel = str(step.get("selector") or "")
                live_label = _call_driver(ctx.driver.read_control_label, sel)
                policy_gate.check_action(
                    ProposedAction(
                        kind="click", target_label=live_label, payload={"selector": sel}
                    )
                )
                _call_driver(ctx.driver.click, sel)
            else:
                _run_non_mutating_step(ctx, step)
            if ctx.dialog_guard is not None:
                ctx.dialog_guard.assert_clear()
            ctx.steps_executed.append(str(step["id"]))
        return ActuatorOutcome(
            self.actuator_id, self.kind, {"steps_executed": list(ctx.steps_executed)}
        )


def _derive_profile_guard(
    profile: WorkstationProfile,
    caller_guard: WorkstationGuard | None,
    probes: Mapping[str, Any],
) -> WorkstationGuard:
    def _pick(name: str, attr: str) -> Any:
        return probes.get(name) or (
            getattr(caller_guard, attr, None) if caller_guard else None
        )

    return WorkstationGuard(
        profile.guard,
        allowed_origins=profile.control_plane.allowed_origins
        or (profile.control_plane.origin,),
        screen_lock_probe=_pick("screen", "_screen_lock_probe"),
        microphone_active_probe=_pick("mic", "_microphone_active_probe"),
        reconciliation_pending_probe=_pick("recon", "_reconciliation_pending_probe"),
        local_datetime_fn=_pick("dt", "_local_datetime_fn"),
    )


def _derive_pack_keys(
    profile: WorkstationProfile,
    caller_keys: Mapping[str, str | Ed25519PublicKey]
    | Sequence[str | Ed25519PublicKey]
    | None,
) -> dict[str, str]:
    pkeys = dict(profile.trusted_pack_signing_keys)
    if not pkeys or caller_keys is None or not isinstance(caller_keys, Mapping):
        return pkeys
    return {
        k: v
        for k, v in pkeys.items()
        if k in caller_keys
        and (not isinstance(caller_keys[k], str) or caller_keys[k] == v)
    }


def _check_mutation_preconditions(
    ctx: _RunContext, pre_steps: Sequence[dict[str, Any]], entity_id: str
) -> None:
    op = ctx.operation
    assert op.identity_selector is not None and op.readback is not None
    mc = op.readback.max_chars
    for step in pre_steps:
        ov = (
            _step_val(step, ctx.params, "path_param", "path")
            if step["action"] == "navigate"
            else None
        )
        _enforce_scope(ctx, "mutation", path_override=ov)
        _run_non_mutating_step(ctx, step)
        ctx.steps_executed.append(str(step["id"]))
    observed_identity = _call_driver(
        ctx.driver.read_text, op.identity_selector, max_chars=mc
    )
    if not _entity_id_matches(entity_id, observed_identity):
        raise WrapBlockedError(
            f"Identity mismatch at {op.identity_selector!r}", code="identity_mismatch"
        )
    if op.prior_state_selector is not None:
        live = _call_driver(
            ctx.driver.read_text, op.prior_state_selector, max_chars=mc
        ).strip()
        if op.forbidden_prior_state is not None and live == op.forbidden_prior_state:
            raise WrapBlockedError(
                f"Forbidden state {live!r}", code="forbidden_field_state"
            )
        if op.expected_prior_state is not None and live != op.expected_prior_state:
            raise WrapBlockedError(
                f"State {live!r} != {op.expected_prior_state!r}",
                code="field_state_mismatch",
            )
    if op.prior_digest_selector is not None:
        exp = _param_str(ctx.params, "prior_state_sha256").strip().lower()
        live_val = _call_driver(
            ctx.driver.read_text, op.prior_digest_selector, max_chars=mc
        )
        if compute_text_sha256(live_val) != exp:
            raise WrapBlockedError(
                "Field digest mismatch", code="prior_state_digest_mismatch"
            )


def _verify_mutation_readback(
    ctx: _RunContext,
    entity_id: str,
    api_cb: Callable[[FlowOperationContract, str, Mapping[str, Any]], bool] | None,
) -> bool:
    _enforce_scope(ctx, "mutation")
    rb = ctx.operation.readback
    assert rb is not None
    if rb.mode == "independent_api":
        if api_cb is None:
            raise SurfaceDriverError(
                "independent_api callback missing",
                reason_code="missing_independent_api_readback",
            )
        return bool(api_cb(ctx.operation, entity_id, ctx.params))
    rb_path = _resolve_readback_path(rb, ctx.params, ctx.driver)
    if rb.target_selector and rb.expected_value_param:
        exp = _param_str(ctx.params, rb.expected_value_param)
        if (
            _call_driver(
                ctx.driver.readback_fresh_get,
                rb_path,
                rb.target_selector,
                max_chars=rb.max_chars,
            )
            != exp
        ):
            return False
    if rb.expected_state_selector:
        obs = _call_driver(
            ctx.driver.readback_fresh_get,
            rb_path,
            rb.expected_state_selector,
            max_chars=rb.max_chars,
        ).strip()
        if rb.forbidden_state_literal is not None and obs == rb.forbidden_state_literal:
            return False
        if rb.expected_state_literal is not None and obs != rb.expected_state_literal:
            return False
    ctx.steps_executed.append(f"readback:{rb.mode}")
    return True


class WorkflowPackExecutor:
    """Domain-agnostic runtime executor for Signed WorkflowPacks over Flow IR."""

    def __init__(
        self,
        *,
        signed_profile: SignedWorkstationProfile,
        profile_trusted_keys: Mapping[str, str] | Sequence[str],
        capability_runtime: CapabilityRuntime,
        driver: SurfaceDriver,
        pack_trusted_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey]
        | None = None,
        device_grant_trusted_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey]
        | None = None,
        guard: WorkstationGuard | None = None,
        flow_bundles: Mapping[str, Mapping[str, Any] | str | bytes] | None = None,
        watermark_store: PackWatermarkStore | None = None,
        control_runtime: WorkstationControlRuntime | None = None,
        independent_api_readback: Callable[
            [FlowOperationContract, str, Mapping[str, Any]], bool
        ]
        | None = None,
        allowed_actions: Collection[str] | None = None,
        min_profile_revision: int = 1,
        screen_lock_probe: Callable[[], bool] | None = None,
        microphone_active_probe: Callable[[], bool] | None = None,
        reconciliation_pending_probe: Callable[[], bool] | None = None,
        local_datetime_fn: Callable[[], datetime] | None = None,
        clock: Callable[[], datetime] | None = None,
        dialog_guard: DialogGuard | None = None,
        dispatch_journal: DispatchJournal | None = None,
        dispatch_journal_path: str | Path | None = None,
        owner_boot_id: str | None = None,
        lease_epoch: int = 1,
    ) -> None:
        self._signed_profile = signed_profile
        self._profile_trusted_keys = profile_trusted_keys
        self._caller_pack_keys = pack_trusted_keys
        self._device_grant_trusted_keys = device_grant_trusted_keys
        self._runtime = capability_runtime
        self._caller_guard = guard
        self._driver = driver
        self._flow_bundles = dict(flow_bundles or {})
        self._watermark_store = watermark_store
        self._control_runtime = control_runtime
        self._api_readback = independent_api_readback
        self._allowed_actions = (
            frozenset(allowed_actions) if allowed_actions is not None else None
        )
        self._min_profile_revision = min_profile_revision
        self._probes = {
            "screen": screen_lock_probe,
            "mic": microphone_active_probe,
            "recon": reconciliation_pending_probe,
            "dt": local_datetime_fn,
        }
        self._clock = clock
        self._dialog_guard = dialog_guard
        self._owner_boot_id = owner_boot_id or generate_boot_id()
        self._lease_epoch = lease_epoch
        if dispatch_journal is not None:
            self._dispatch_journal: DispatchJournal | None = dispatch_journal
        elif dispatch_journal_path is not None:
            self._dispatch_journal = DispatchJournal(
                dispatch_journal_path,
                clock=clock or (lambda: datetime.now(timezone.utc)),
            )
        else:
            self._dispatch_journal = None
        if self._dispatch_journal is not None:
            self._dispatch_journal.sweep_stale_dispatches(self._owner_boot_id)
        self._guard_cache: tuple[str, int, WorkstationGuard] | None = None
        existing = getattr(self._runtime.router, "_actuators", {}).get(_ACTUATOR_ID)
        if isinstance(existing, _WorkflowPackActuator):
            self._actuator = existing
        else:
            self._actuator = _WorkflowPackActuator()
            self._runtime.router.register(self._actuator)

    def _effective_dialog_guard(self) -> DialogGuard | None:
        if self._dialog_guard is not None:
            return self._dialog_guard
        driver_guard = getattr(self._driver, "dialog_guard", None)
        return driver_guard if isinstance(driver_guard, DialogGuard) else None

    def _active_guards(
        self, profile: WorkstationProfile
    ) -> tuple[WorkstationGuard, ...]:
        if self._guard_cache and self._guard_cache[:2] == (
            profile.profile_id,
            profile.revision,
        ):
            pguard = self._guard_cache[2]
        else:
            pguard = _derive_profile_guard(profile, self._caller_guard, self._probes)
            self._guard_cache = (profile.profile_id, profile.revision, pguard)
        return (
            (pguard, self._caller_guard)
            if self._caller_guard is not None
            else (pguard,)
        )

    def _prepare(
        self,
        signed_pack: SignedWorkflowPack,
        op_name: str,
        *,
        expected_kind: Literal["read_only", "mutation"],
        flow_bundle: Mapping[str, Any] | str | bytes | None,
        min_pack_serial: int,
    ) -> tuple[
        WorkstationProfile,
        WorkflowPack,
        FlowOperationContract,
        tuple[dict[str, Any], ...],
        str,
    ]:
        def _abort(
            code: str, detail: str = "", pid: str = "", psha: str = "", fsha: str = ""
        ) -> None:
            raise _PackAbort(
                PackExecutionResult("blocked", code, detail, op_name, pid, psha, fsha)
            )

        now = self._clock() if self._clock else None
        wm = self._watermark_store
        eff_rev = max(
            self._min_profile_revision,
            wm.get_profile_min_revision(self._signed_profile.profile.profile_id)
            if wm
            else 1,
        )
        try:
            profile = verify_workstation_profile(
                self._signed_profile,
                self._profile_trusted_keys,
                min_revision=eff_rev,
                now=now,
            )
        except ProfileVerificationError as exc:
            _abort(f"profile_{exc.reason_code}", exc.detail)
        pid = signed_pack.pack.pack_id
        if not profile.capabilities.ui_automation:
            _abort(
                "ui_automation_disabled_by_profile",
                "profile disables ui_automation",
                pid,
            )
        pack_keys = _derive_pack_keys(profile, self._caller_pack_keys)
        if not pack_keys:
            _abort(
                "profile_has_no_trusted_pack_keys",
                "no trusted pack keys in profile",
                pid,
            )
        eff_ser = max(min_pack_serial, wm.get_pack_min_serial(pid) if wm else 1)
        try:
            pack = verify_workflow_pack(
                signed_pack, pack_keys, min_serial=eff_ser, now=now
            )
            if wm is not None:
                wm.advance_profile_revision(profile.profile_id, profile.revision)
                wm.advance_pack_serial(pack.pack_id, pack.serial)
        except WorkflowPackVerificationError as exc:
            _abort(exc.reason_code, exc.detail, pid)
        psha = compute_pack_sha256(pack)
        if profile.allowed_operations and op_name not in profile.allowed_operations:
            _abort("operation_not_allowed_by_profile", "", pack.pack_id, psha)
        if self._allowed_actions is not None and op_name not in self._allowed_actions:
            _abort("operation_not_allowed", "", pack.pack_id, psha)
        op = pack.get_operation(op_name)
        if op is None:
            _abort("unknown_operation", "", pack.pack_id, psha)
        assert op is not None
        if op.action_kind != expected_kind:
            code = (
                "mutation_operation_requires_confirmed_write"
                if expected_kind == "read_only"
                else "operation_not_mutation"
            )
            _abort(code, "", pack.pack_id, psha, op.flow_bundle_sha256)
        cand = flow_bundle
        if cand is None:
            for k in (op.flow_bundle_sha256, op.operation_name, op.entry_workflow_id):
                if k in self._flow_bundles:
                    cand = self._flow_bundles[k]
                    break
        if cand is None:
            _abort("missing_flow_bundle", "", pack.pack_id, psha, op.flow_bundle_sha256)
        try:
            steps = _decode_and_extract_steps(cand, op)  # type: ignore[arg-type]
        except WrapBlockedError as exc:
            _abort(
                str(getattr(exc, "code", "") or "invalid_flow_bundle"),
                str(exc),
                pack.pack_id,
                psha,
                op.flow_bundle_sha256,
            )
        return profile, pack, op, steps, psha

    def execute_read(
        self,
        signed_pack: SignedWorkflowPack,
        operation_name: str,
        params: Mapping[str, Any] | None = None,
        *,
        flow_bundle: Mapping[str, Any] | str | bytes | None = None,
        min_pack_serial: int = 1,
    ) -> PackExecutionResult:
        """Execute a bounded read-only Flow IR operation from a verified WorkflowPack."""
        try:
            profile, pack, op, steps, psha = self._prepare(
                signed_pack,
                operation_name,
                expected_kind="read_only",
                flow_bundle=flow_bundle,
                min_pack_serial=min_pack_serial,
            )
        except _PackAbort as exc:
            return exc.result
        if any(s["action"] in _MUTATING_ACTIONS for s in steps):
            return PackExecutionResult(
                "blocked",
                "mutation_in_readonly_bundle",
                "",
                operation_name,
                pack.pack_id,
                psha,
                op.flow_bundle_sha256,
            )
        try:
            validated_params = _validate_json_params(params or {})
        except WrapBlockedError as exc:
            return PackExecutionResult(
                "blocked",
                str(getattr(exc, "code", "") or "invalid_param_type"),
                str(exc),
                operation_name,
                pack.pack_id,
                psha,
                op.flow_bundle_sha256,
            )
        ctx = _RunContext(
            op,
            validated_params,
            self._driver,
            self._active_guards(profile),
            self._control_runtime,
            self._runtime.abort_event,
            [],
            {},
            dialog_guard=self._effective_dialog_guard(),
        )
        for step in steps:
            try:
                ov = (
                    _step_val(step, ctx.params, "path_param", "path")
                    if step["action"] == "navigate"
                    else None
                )
                _enforce_scope(ctx, "read_only", path_override=ov)
                _run_non_mutating_step(ctx, step)
            except WrapBlockedError as exc:
                code = str(getattr(exc, "code", "") or "step_blocked")
                st: ExecutionStatus = (
                    "paused"
                    if code in _PAUSE_GUARD_CODES
                    or code in {"origin_mismatch", "identity_mismatch"}
                    else "blocked"
                )
                return PackExecutionResult(
                    st,
                    code,
                    str(exc),
                    operation_name,
                    pack.pack_id,
                    psha,
                    op.flow_bundle_sha256,
                    "",
                    dict(ctx.reads),
                    None,
                    tuple(ctx.steps_executed),
                )
            except SurfaceDriverError as exc:
                return PackExecutionResult(
                    "failed",
                    exc.reason_code,
                    str(exc),
                    operation_name,
                    pack.pack_id,
                    psha,
                    op.flow_bundle_sha256,
                    "",
                    dict(ctx.reads),
                    None,
                    tuple(ctx.steps_executed),
                )
            ctx.steps_executed.append(str(step["id"]))
        return PackExecutionResult(
            "completed",
            "ok",
            f"read operation {operation_name!r} finished",
            operation_name,
            pack.pack_id,
            psha,
            op.flow_bundle_sha256,
            "",
            dict(ctx.reads),
            None,
            tuple(ctx.steps_executed),
        )

    def execute_confirmed_write(
        self,
        signed_pack: SignedWorkflowPack,
        operation_name: str,
        *,
        tenant_id: str,
        entity_id: str,
        request_id: str,
        params: Mapping[str, Any],
        approval_envelope: dict[str, Any] | None,
        approval_trusted_key: Ed25519PublicKey | None,
        device_grant: SignedDeviceGrant | None = None,
        device_grant_trusted_keys: Mapping[str, str | Ed25519PublicKey]
        | Sequence[str | Ed25519PublicKey]
        | None = None,
        flow_bundle: Mapping[str, Any] | str | bytes | None = None,
        min_pack_serial: int = 1,
        dispatch_journal: DispatchJournal | None = None,
        disposition_session: DispositionSession | None = None,
        staged_cart_plan: StagedCartPlan | None = None,
        staged_cart_readback_provider: Callable[
            [StagedCartPlan, Mapping[str, Any]],
            tuple[Sequence[str | Mapping[str, Any]], str],
        ]
        | None = None,
        secondary_entity_id: str | None = None,
        pre_state_sha256: str | None = None,
        expected_post_state_sha256: str | None = None,
    ) -> PackExecutionResult:
        """Execute a confirmed mutating Flow IR operation through CapabilityRuntime."""
        if device_grant is None:
            return PackExecutionResult(
                "blocked",
                "device_grant_required",
                "signed device grant required",
                operation_name,
                signed_pack.pack.pack_id,
            )
        try:
            profile, pack, op, steps, psha = self._prepare(
                signed_pack,
                operation_name,
                expected_kind="mutation",
                flow_bundle=flow_bundle,
                min_pack_serial=min_pack_serial,
            )
        except _PackAbort as exc:
            return exc.result

        fsha = op.flow_bundle_sha256
        try:
            validated_params = _validate_json_params(params)
        except WrapBlockedError as exc:
            return PackExecutionResult(
                "blocked",
                str(getattr(exc, "code", "") or "invalid_param_type"),
                str(exc),
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )

        intent = build_workflow_intent(
            tenant_id=tenant_id,
            entity_id=entity_id,
            pack_id=pack.pack_id,
            pack_serial=pack.serial,
            pack_sha256=psha,
            flow_bundle_sha256=fsha,
            operation_name=operation_name,
            request_id=request_id,
            params=validated_params,
        )
        intent_digest = hashlib.sha256(canonical_json_bytes(intent)).hexdigest()

        grant_keys = (
            device_grant_trusted_keys
            if device_grant_trusted_keys is not None
            else self._device_grant_trusted_keys
        )
        if not grant_keys:
            return PackExecutionResult(
                "blocked",
                "device_grant_invalid",
                "no trusted device grant signing keys configured",
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )
        try:
            verify_device_grant(
                device_grant,
                grant_keys,
                expected_tenant_id=tenant_id,
                expected_operation_id=request_id,
                expected_intent_sha256=intent_digest,
                now=self._clock() if self._clock else None,
            )
        except DeviceGrantVerificationError as exc:
            return PackExecutionResult(
                "blocked",
                exc.reason_code,
                exc.detail,
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )

        if disposition_session is not None:
            if callable(getattr(disposition_session, "check_finalization", None)):
                fin_check = disposition_session.check_finalization()
                can_fin = bool(fin_check.can_finalize)
                reasons = list(fin_check.blocking_reasons)
            else:
                raw_fin = disposition_session.can_finalize()
                if isinstance(raw_fin, tuple):
                    can_fin = bool(raw_fin[0])
                    reasons = list(raw_fin[1])
                else:
                    can_fin = bool(getattr(raw_fin, "can_finalize", raw_fin))
                    reasons = list(getattr(raw_fin, "blocking_reasons", []))
            if not can_fin:
                return PackExecutionResult(
                    "blocked",
                    "disposition_not_finalized",
                    "; ".join(reasons) or "disposition session cannot be finalized",
                    operation_name,
                    pack.pack_id,
                    psha,
                    fsha,
                )

        if staged_cart_plan is not None:
            if not _entity_id_matches(entity_id, staged_cart_plan.entity_id):
                return PackExecutionResult(
                    "blocked",
                    "staged_cart_entity_mismatch",
                    f"staged_cart_plan.entity_id {staged_cart_plan.entity_id!r} "
                    f"does not match entity_id {entity_id!r}",
                    operation_name,
                    pack.pack_id,
                    psha,
                    fsha,
                )
            if staged_cart_readback_provider is None:
                return PackExecutionResult(
                    "blocked",
                    "staged_cart_observer_required",
                    "runner-owned staged_cart_readback_provider is required when staged_cart_plan is supplied",
                    operation_name,
                    pack.pack_id,
                    psha,
                    fsha,
                )

        journal = (
            dispatch_journal if dispatch_journal is not None else self._dispatch_journal
        )
        if journal is None:
            return PackExecutionResult(
                "blocked",
                "dispatch_journal_required",
                "durable DispatchJournal is required for confirmed mutations",
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )

        if (
            not op.first_mutation_step_id
            or not op.identity_selector
            or not op.readback
            or op.readback.mode == "none"
        ):
            return PackExecutionResult(
                "blocked",
                "operation_not_mutation",
                "",
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )
        first_idx = next(
            (i for i, s in enumerate(steps) if s["id"] == op.first_mutation_step_id),
            None,
        )
        if first_idx is None:
            return PackExecutionResult(
                "blocked",
                "first_mutation_step_not_found",
                "",
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )
        pre_steps, mut_steps = steps[:first_idx], steps[first_idx:]
        if any(s["action"] in _MUTATING_ACTIONS for s in pre_steps):
            return PackExecutionResult(
                "blocked",
                "mutation_before_boundary",
                "",
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )
        if not any(s["action"] in _MUTATING_ACTIONS for s in mut_steps):
            return PackExecutionResult(
                "blocked",
                "missing_mutating_step",
                "",
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )

        dialog_guard = self._effective_dialog_guard()
        ctx = _RunContext(
            op,
            validated_params,
            self._driver,
            self._active_guards(profile),
            self._control_runtime,
            self._runtime.abort_event,
            [],
            {},
            mut_steps,
            dialog_guard=dialog_guard,
        )

        # Check WorkstationGuard & DialogGuard BEFORE consuming approval nonce.
        try:
            first_ov = (
                _step_val(pre_steps[0], ctx.params, "path_param", "path")
                if pre_steps and pre_steps[0]["action"] == "navigate"
                else None
            )
            _enforce_scope(ctx, "mutation", path_override=first_ov)
        except WrapBlockedError as exc:
            code = str(getattr(exc, "code", "") or "guard_blocked")
            st: ExecutionStatus = (
                "paused"
                if code in _PAUSE_GUARD_CODES or "human_takeover" in code
                else "blocked"
            )
            return PackExecutionResult(
                st, code, str(exc), operation_name, pack.pack_id, psha, fsha
            )
        except SurfaceDriverError as exc:
            return PackExecutionResult(
                "failed",
                exc.reason_code,
                str(exc),
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )

        if self._control_runtime is not None:
            try:
                self._control_runtime.begin_mutation(request_id)
            except ControlChannelError as exc:
                return PackExecutionResult(
                    "blocked",
                    exc.error_code,
                    str(exc),
                    operation_name,
                    pack.pack_id,
                    psha,
                    fsha,
                )

        contract = build_workflow_contract(pack, op)

        pre_digest = _compute_real_pre_state_sha256(
            self._driver, op, ctx.params, pre_state_sha256
        )
        post_digest = _compute_real_expected_post_state_sha256(
            op, ctx.params, staged_cart_plan, expected_post_state_sha256
        )
        sec_id = (
            secondary_entity_id
            if secondary_entity_id is not None
            else (
                staged_cart_plan.secondary_entity_id
                if staged_cart_plan is not None
                else None
            )
        )
        journal_started = False
        try:
            journal.begin_dispatch(
                operation_id=request_id,
                tenant_id=tenant_id,
                entity_id=entity_id,
                secondary_entity_id=sec_id,
                intent_sha256=intent_digest,
                pre_state_sha256=pre_digest,
                expected_post_state_sha256=post_digest,
                owner_boot_id=self._owner_boot_id,
                lease_epoch=self._lease_epoch,
            )
            journal_started = True
        except EntityHoldActiveError as exc:
            if self._control_runtime is not None:
                self._control_runtime.complete_mutation(request_id)
            return PackExecutionResult(
                "needs_reconciliation",
                "entity_hold_active",
                str(exc),
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )
        except DuplicateOperationError as exc:
            if self._control_runtime is not None:
                self._control_runtime.complete_mutation(request_id)
            return PackExecutionResult(
                "blocked",
                "duplicate_operation_id",
                str(exc),
                operation_name,
                pack.pack_id,
                psha,
                fsha,
            )

        def _independent_verifier(_outcome: ActuatorOutcome) -> bool:
            if not _verify_mutation_readback(ctx, entity_id, self._api_readback):
                return False
            if staged_cart_plan is not None:
                assert staged_cart_readback_provider is not None
                obs_items, obs_status = staged_cart_readback_provider(
                    staged_cart_plan, ctx.params
                )
                cart_rb = verify_staged_cart_readback(
                    staged_cart_plan,
                    observed_items=obs_items,
                    observed_cart_status=obs_status,
                )
                ctx.staged_cart_readback = cart_rb
                if not cart_rb.verified:
                    return False
            return True

        self._actuator.set_context(ctx)
        try:
            receipt = self._runtime.execute(
                contract=contract,
                entity_id=entity_id,
                intent=intent,
                precondition_check=lambda: _check_mutation_preconditions(
                    ctx, pre_steps, entity_id
                ),
                independent_verifier=_independent_verifier,
                signed_approval=approval_envelope,
                trusted_approval_key=approval_trusted_key,
                preferred_actuator_id=_ACTUATOR_ID,
                tenant_id=tenant_id,
            )
        except BaseException as exc:
            if journal is not None and journal_started:
                journal.mark_uncertain(
                    request_id, reason=f"{type(exc).__name__}: {exc}"
                )
            raise
        finally:
            self._actuator.set_context(None)

        if dialog_guard is not None and dialog_guard.halted:
            if journal is not None and journal_started:
                journal.mark_uncertain(request_id, reason="dialog_hard_halt")
            if self._control_runtime is not None:
                self._control_runtime.set_last_error_code("dialog_hard_halt")
            dialog_guard.assert_clear()

        if journal is not None and journal_started:
            journal_mapped = _RECEIPT_STATUS_MAP.get(receipt.status, "failed")
            if journal_mapped == "completed":
                journal.settle_terminal(
                    request_id,
                    confirmed=True,
                    receipt_sha256=receipt.receipt_sha256
                    or compute_text_sha256(f"confirmed:{request_id}"),
                )
            elif receipt.status in {"blocked_policy", "blocked_precondition"}:
                journal.settle_terminal(
                    request_id,
                    confirmed=False,
                    receipt_sha256=receipt.receipt_sha256
                    or compute_text_sha256(f"rejected:{request_id}:{receipt.detail}"),
                )
            else:
                journal.mark_uncertain(
                    request_id, reason=receipt.detail or receipt.status
                )

        if self._control_runtime is not None:
            if receipt.status == "needs_reconciliation":
                self._control_runtime.set_last_error_code(
                    receipt.detail or "needs_reconciliation"
                )
            else:
                self._control_runtime.complete_mutation(request_id)

        mapped = _RECEIPT_STATUS_MAP.get(receipt.status, "failed")
        reason = receipt.detail or receipt.status
        # NEVER mask needs_reconciliation as paused.
        if mapped != "needs_reconciliation" and (
            "human_takeover" in reason or reason in _PAUSE_GUARD_CODES
        ):
            mapped = "paused"
            if "human_takeover" in reason:
                reason = "human_takeover_hold"
        evidence_tier = str(
            getattr(self._driver, "last_readback_evidence_tier", "") or ""
        )
        return PackExecutionResult(
            mapped,
            reason,
            receipt.detail,
            operation_name,
            pack.pack_id,
            psha,
            fsha,
            op.readback.mode,
            dict(ctx.reads),
            receipt,
            tuple(ctx.steps_executed),
            ctx.staged_cart_readback,
            evidence_tier,
        )


__all__ = [
    "DeviceGrantVerificationError",
    "ExecutionStatus",
    "InMemorySurfaceDriver",
    "PackExecutionResult",
    "PlaywrightSurfaceDriver",
    "SignedDeviceGrant",
    "SurfaceDriver",
    "SurfaceDriverError",
    "WorkflowPackExecutor",
    "build_workflow_contract",
    "build_workflow_intent",
    "sign_device_grant",
    "verify_device_grant",
]
