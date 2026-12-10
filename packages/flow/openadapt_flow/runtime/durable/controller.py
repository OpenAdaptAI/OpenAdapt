"""The durable-run controller: the replayer's Tier-3 hook (RFC §5).

``DurableRun`` is the object the ``Replayer`` drives to make a run durable. It
owns the :class:`~.checkpoint.CheckpointStore` and turns each ``StepResult``
into the right durable artifact:

- a VERIFIED step (``result.ok``) -> a :class:`~.checkpoint.RunCheckpoint`
  written under ``run_dir/checkpoints/`` (the resume point advances);
- a HALTED step (``not result.ok``) -> a
  :class:`~.checkpoint.PendingEscalation` written to
  ``run_dir/pending_escalation.json`` that captures WHY the run paused, the
  proposed operator options, and the last verified checkpoint to resume from.

The replayer's coupling to this module is intentionally TINY, so the Phase-2
state-machine interpreter (which rewrites ``replayer.py`` heavily) can keep it
across the rebase. The touch-points are:

1. ``Replayer.__init__`` accepts ``durable: bool = False`` and stores it.
2. ``Replayer.run`` accepts ``resume_from: Optional[int] = None``; when
   durability is on it constructs one ``DurableRun`` and, per step, calls
   :meth:`DurableRun.record` right after the result is appended.
3. A resume skips already-verified steps and pre-loads their results via
   :func:`resumed_step_results`.

Nothing here makes a model call or touches the backend/vision -- durability is
pure bookkeeping over the ``StepResult`` the replayer already produces.
"""

from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Optional, TypeVar

from openadapt_flow.bundle_validation import BundleIntegrityError
from openadapt_flow.ir import (
    ActionDeliveryUncertainty,
    BusinessDecisionEvidence,
    ProgramExceptionEvidence,
    ProgramTransitionEvidence,
    StateKind,
    Step,
    StepResult,
    Workflow,
)
from openadapt_flow.runtime.authorization import (
    GovernedRunAuthorization,
    RuntimeParamScalar,
)
from openadapt_flow.runtime.durable.approval import StateDiverged, approval_pause_digest
from openadapt_flow.runtime.durable.checkpoint import (
    CheckpointStore,
    DeferredReadback,
    PendingEscalation,
    RunCheckpoint,
    RunManifest,
    _now_after,
    _now_not_before,
)
from openadapt_flow.runtime.durable.first_local_delivery import (
    FIRST_LOCAL_DELIVERY,
    FIRST_LOCAL_DELIVERY_CAUSE,
    FirstLocalDeliveryHeld,
    is_first_local_delivery,
    require_current_local_delivery_owner,
)
from openadapt_flow.runtime.durable.program_checkpoint import (
    GraphFrame,
    ProgramCheckpoint,
    ProgramDeliveryCursor,
    bundle_version,
    history_hash,
)

if TYPE_CHECKING:
    from openadapt_flow.runtime.durable.attended import TransitionObservation

HUMAN_REQUIRED_MARKERS: tuple[str, ...] = (
    "captcha",
    "verify you are human",
    "verify that you are human",
    "i'm not a robot",
    "i am not a robot",
    "unusual traffic",
    "press and hold",
    "multi-factor",
    "multifactor",
    "two-factor",
    "one-time passcode",
    "one-time code",
    "enter the verification code",
    "enter verification code",
    "code sent to",
    "session expired",
    "sign in again",
    "log in again",
)
_HUMAN_REQUIRED_TOKEN_RE = re.compile(r"(?<![a-z0-9])(?:2fa|mfa)(?![a-z0-9])")


def looks_like_human_required(*texts: Optional[str]) -> bool:
    """Recognize a visible human-presence/authentication interruption.

    The result is only a halt classification.  It never triggers a solver,
    retry, click, key entry, or model call.
    """
    for text in texts:
        if not text:
            continue
        lowered = text.lower()
        if any(marker in lowered for marker in HUMAN_REQUIRED_MARKERS):
            return True
        if _HUMAN_REQUIRED_TOKEN_RE.search(lowered):
            return True
    return False


def verified_checkpoint(
    *,
    run_id: str,
    workflow_name: str,
    bundle_version: str,
    step_index: int,
    step: Step,
    result: StepResult,
    params: dict[str, RuntimeParamScalar],
    governed_authorization: Optional[GovernedRunAuthorization],
    active_surface: Optional[str] = None,
    surface_observations: Optional[dict[str, Any]] = None,
) -> RunCheckpoint:
    """The checkpoint for one verified step, after its action evidence passed.

    Raises :class:`StateDiverged` when the result's action evidence is not
    complete enough to prove the step.
    """

    from openadapt_flow.action_evidence import action_evidence_error

    profile = (
        governed_authorization.execution_profile
        if governed_authorization is not None
        else None
    )
    identity_required = bool(
        step.identity_armed
        or (
            governed_authorization is not None
            and governed_authorization.requires_verified_identity(step.id)
        )
    )
    evidence_error = action_evidence_error(
        step,
        result,
        params=params,
        identity_required=identity_required,
        strict_production=(profile in {"standard", "regulated"} and identity_required),
    )
    if evidence_error is not None:
        raise StateDiverged(
            "refusing a durable checkpoint with invalid action evidence: "
            f"{evidence_error}"
        )
    return RunCheckpoint(
        run_id=run_id,
        workflow_name=workflow_name,
        bundle_version=bundle_version,
        step_index=step_index,
        step_id=step.id,
        intent=step.intent,
        next_step_index=step_index + 1,
        params=dict(params),
        effect_verified=result.effect_verified,
        effect_approved_unverified=result.effect_approved_unverified,
        effect_contract_hashes=list(result.effect_contract_hashes),
        effect_evidence=list(result.effect_evidence),
        identity=result.identity,
        input_verified=result.input_verified,
        starting_state_settled=result.starting_state_settled,
        delivery_attempted=result.delivery_attempted,
        delivery_receipt=result.delivery_receipt,
        drag_end_resolution=result.drag_end_resolution,
        fresh_actuation_events=list(result.fresh_actuation_events),
        before_png=result.before_png,
        governed_authorization_id=(
            governed_authorization.authorization_id
            if governed_authorization is not None
            else None
        ),
        governed_approval_source=(
            governed_authorization.approval_source
            if governed_authorization is not None
            else None
        ),
        postconditions_ok=result.postconditions_ok,
        expected_postconditions=(
            [condition.model_copy(deep=True) for condition in step.expect]
            if not result.skipped
            else []
        ),
        skipped=result.skipped,
        actuation=result.actuation,
        delivery_uncertainty=result.delivery_uncertainty,
        resolution=result.resolution,
        drift_oracle_calls=result.drift_oracle_calls,
        heal=result.heal,
        surface=result.surface,
        active_surface=active_surface,
        surface_observations=dict(surface_observations or {}),
    )


#: The only option on a first local delivery's write-ahead pause. That
#: delivery may have started and is never resent (an uncertain-retry approval
#: is refused), so reconciling is the one way forward.
FIRST_LOCAL_RECONCILE_OPTION = "reconcile without repeating delivery"

_RECONCILE_OPTIONS = (
    "Reconcile the live application and independently verify whether "
    "the effect landed; the attended Continue path can checkpoint the "
    "verified outcome without repeating the action",
    "If reconciliation proves a retry is necessary, record a fresh "
    "approval explicitly authorizing one uncertain-delivery retry",
)


def _without_plain_resume(options: list[str]) -> list[str]:
    """Swap a plain "approve and resume" option for the reconcile options.

    The step may already have written its record, so an ordinary resume is
    refused; offering it would point the operator at a dead end.
    """

    kept = [option for option in options if not option.startswith("Approve and RESUME")]
    at = len(kept) - 1 if kept and kept[-1].startswith("Abort") else len(kept)
    return kept[:at] + list(_RECONCILE_OPTIONS) + kept[at:]


def post_delivery_uncertainty(
    step: Optional[Step], result: StepResult
) -> Optional[ActionDeliveryUncertainty]:
    """Uncertainty for a consequential step that halted after its delivery.

    ``delivery_uncertainty`` is otherwise set only when the delivery itself
    raised. A save that was sent cleanly and then failed its record check
    (timed out, refuted, unreadable) can still have landed, so retrying it on
    an ordinary resume can write the record twice. A step counts as
    consequential when it carries a record check or is marked irreversible.
    A step that positively never sent its action (``delivery_attempted`` is
    False) or that ended verified is not affected. An unknown step (``None``)
    counts as consequential.
    """

    if result.ok or result.skipped or result.delivery_attempted is False:
        return None
    if step is not None and not step.effects and step.risk != "irreversible":
        return None
    from openadapt_flow.transaction import _reached_delivery

    if result.delivery_attempted is not True and not _reached_delivery(result):
        return None
    return ActionDeliveryUncertainty(
        operation=step.action.value if step is not None else "unknown",
        native=False,
        observed_at=_utc_now(),
        cause_type="post_delivery_unverified",
        verification_attempted=result.effect_verified is not None
        or result.postconditions_ok is not None,
        postconditions_confirmed=result.postconditions_ok,
        effects_confirmed=result.effect_verified,
    )


def _program_pause_step(
    workflow: Optional[Workflow],
    state_id: str,
    frames: Optional[list[GraphFrame]],
) -> Optional[Step]:
    """The action step of the program state that paused, if it can be found."""

    if workflow is None or workflow.program is None or not frames:
        return None
    leaf = frames[-1]
    graph = (
        workflow.program
        if leaf.graph_id == "__program__"
        else workflow.subflows.get(leaf.graph_id)
    )
    if graph is None or leaf.state_id != state_id:
        return None
    state = graph.states.get(state_id)
    return state.step if state is not None else None


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def classify_halt(step: Optional[Step], result: StepResult) -> tuple[str, list[str]]:
    """Categorize a halt and propose operator options.

    Maps the replayer's halt reason (``result.error`` plus the
    ``result.effect_results`` audit lines and the identity verdict) to a coarse
    machine ``category`` and a list of human-facing ``proposed_options``. The
    options are advisory next actions for the operator reviewing the pause;
    "approve and resume from the last verified checkpoint" and "abort" are
    always offered, alongside cause-specific guidance derived from the halt
    reason / compensation escalation.

    Returns ``(category, proposed_options)``.
    """
    error = result.error or ""
    lower = error.lower()
    effect_lines = result.effect_results or []
    effect_blob = " ".join(effect_lines).lower()

    resume = (
        "Approve and RESUME from the last verified checkpoint (re-runs only "
        "this step onward; already-confirmed steps are not repeated)"
    )
    abort = "Abort the run and discard the pending escalation"

    from openadapt_flow.approval_mode.model import (
        ITEM_APPROVAL_PAUSE_MARKER,
        ITEM_DECLINED_MARKER,
    )

    if error.startswith(ITEM_DECLINED_MARKER):
        # A person answered "Don't save". The pause is terminal: no approval,
        # resume or attended action can save this item.
        return "item_declined", [
            "A person declined this save; the item is over. Start a new item "
            "if it should be entered again",
        ]
    if error.startswith(ITEM_APPROVAL_PAUSE_MARKER):
        # Per-item approval is answered only through the item-approval
        # command from Desktop's Run it, never by a generic approve, Continue
        # or Skip: Continue checks a step a person finished by hand, and this
        # save hasn't happened.
        return "item_approval", [
            "Approve or decline this item in Desktop's Run it "
            "(openadapt-flow item-approval approve|decline)",
            abort,
        ]

    if "business decision" in lower:
        return "business_decision", [
            "Answer one declared finite option through the business decision surface",
            abort,
        ]

    if result.delivery_uncertainty is not None:
        return "delivery_uncertain", [*_RECONCILE_OPTIONS, abort]

    # CAPTCHA, MFA, and re-authentication are human-presence requirements.
    # OpenAdapt only halts and leaves the live application to the operator.
    if looks_like_human_required(error):
        return "human_required", [
            "Complete the challenge or authentication in the LIVE application "
            "yourself; OpenAdapt never answers, solves, or retries it",
            resume,
            abort,
        ]

    # System-of-record effect halts (the richest signal -- effect_verified is
    # explicitly False and the verdict lines carry the cause).
    if result.effect_verified is False or "system of record" in lower:
        if "operator confirmation" in effect_blob or "placeholder" in lower:
            return "placeholder_effect", [
                "Complete the system-of-record binding the compiler flagged as "
                "app-specific (endpoint / record selector / idempotency key) "
                "and clear the effect's needs_operator_confirmation flag",
                resume,
                abort,
            ]
        if "no effectverifier" in effect_blob or "no effectverifier" in lower:
            return "effect_unverifiable", [
                "Configure an EffectVerifier bound to this deployment's system "
                "of record, then re-run",
                abort,
            ]
        if "escalat" in lower or "escalat" in effect_blob:
            return "effect_escalated", [
                "Inspect the system of record and correct it (the automatic "
                "compensation could not safely undo the fault)",
                resume,
                abort,
            ]
        if "indeterminate" in lower or "indeterminate" in effect_blob:
            return "effect_indeterminate", [
                "Restore reachability of the system of record and confirm "
                "whether the write landed",
                resume,
                abort,
            ]
        if "refuted" in lower or "refuted" in effect_blob:
            return "effect_refuted", [
                "Investigate the system of record: the screen showed success "
                "but the record is missing/duplicated/wrong; correct it",
                resume,
                abort,
            ]
        return "effect_refuted", [
            "Investigate the system-of-record effect that could not be "
            "confirmed and correct the record",
            resume,
            abort,
        ]

    # Phase-1 guard / wait_until precondition halts.
    if (
        "precondition" in lower
        or "guard" in lower
        or "wait_until" in lower
        or ("readiness" in lower)
    ):
        return "unmet_guard", [
            "Satisfy the step's precondition (bring the app to the expected "
            "state), then resume",
            resume,
            abort,
        ]

    # Disambiguation (which entity / which of several matches).
    if "disambigu" in lower or "ambiguous" in lower:
        return "disambiguation", [
            "Choose the intended target/entity for this step, then resume",
            resume,
            abort,
        ]

    # Pre-click identity gate (wrong-entity refusal or unreadable/abstain).
    if result.identity is not None and (
        "identity" in lower or "refusing to act" in lower
    ):
        return "identity", [
            "Confirm the resolved target is the intended entity (the identity "
            "band could not be certified), then resume",
            resume,
            abort,
        ]

    if "postconditions failed" in lower or "semantic drift" in lower:
        return "postcondition", [
            "Verify the app reached the expected screen state; re-run this step "
            "once the drift is understood",
            resume,
            abort,
        ]

    if "is not actionable" in lower:
        return "resolution", [
            "The target is on the page but covered or off screen; close what "
            "covers it (a dialog, banner or toast), then resume",
            resume,
            abort,
        ]

    if "could not resolve" in lower or "all resolution rungs failed" in lower:
        return "resolution", [
            "The target could not be located on screen; confirm the app view "
            "matches the recording, then resume",
            resume,
            abort,
        ]

    return "halt", [resume, abort]


_CheckpointT = TypeVar("_CheckpointT", RunCheckpoint, ProgramCheckpoint)


class DurableRun:
    """Per-run Tier-3 controller: writes checkpoints and pending escalations.

    Constructed once by the replayer when durability is enabled. It writes a
    :class:`~.checkpoint.RunManifest` up front (so a resume can reconstruct the
    run from ``run_dir`` alone) and then records one artifact per step.
    """

    def __init__(
        self,
        run_dir: Path | str,
        *,
        run_id: str,
        workflow_name: str,
        bundle_dir: Path | str,
        params: dict[str, RuntimeParamScalar],
        worklists: dict[str, list[dict[str, str]]],
        idempotency_key: Optional[str] = None,
        save_healed_to: Optional[Path | str] = None,
        key: Optional[str] = None,
        governed_authorization: Optional[GovernedRunAuthorization] = None,
        delivery_authority_kind: Literal[
            "customer_local", "cloud_runner"
        ] = "customer_local",
        remote_delivery_run_id: Optional[str] = None,
        managed_dispatch_binding_sha256: Optional[str] = None,
        screenshots_may_leave_box: bool = False,
        synthetic_app: bool = False,
        model_calls: int = 0,
        external_network_calls: Literal["none", "observed", "unknown"] = "unknown",
        resume_existing: bool = False,
    ) -> None:
        # ``key`` (None by default) opts the durable artifacts into AES-256-GCM
        # encryption-at-rest; unset => plaintext, exactly as before.
        if not run_id:
            raise StateDiverged("a durable run requires a nonempty run identity")
        self.store = CheckpointStore(run_dir, key=key)
        from openadapt_flow.runtime.durable.authority import DurableAuthority

        self._authority = DurableAuthority(run_dir, self.store)
        self.run_id = run_id
        self.workflow_name = workflow_name
        self.bundle_dir = Path(bundle_dir).resolve()
        self.bundle_version = bundle_version(self.bundle_dir)
        self.governed_authorization = governed_authorization
        if delivery_authority_kind == "cloud_runner" and not remote_delivery_run_id:
            raise StateDiverged("a managed durable run requires its Cloud run identity")
        if (
            delivery_authority_kind == "customer_local"
            and remote_delivery_run_id is not None
        ):
            raise StateDiverged("a local durable run cannot carry a Cloud run identity")
        existing = self.store.read_manifest()
        namespace_id = (
            existing.namespace_id
            if resume_existing and existing is not None
            else secrets.token_hex(16)
        )
        canonical_run_dir = (
            existing.canonical_run_dir
            if resume_existing and existing is not None
            else str(Path(run_dir).resolve())
        )
        manifest = RunManifest(
            run_id=run_id,
            namespace_id=namespace_id,
            canonical_run_dir=canonical_run_dir,
            workflow_name=workflow_name,
            bundle_dir=str(self.bundle_dir),
            params=dict(params),
            idempotency_key=idempotency_key,
            worklists=worklists,
            governed_authorization=governed_authorization,
            delivery_authority_kind=delivery_authority_kind,
            remote_delivery_run_id=remote_delivery_run_id,
            managed_dispatch_binding_sha256=managed_dispatch_binding_sha256,
            screenshots_may_leave_box=screenshots_may_leave_box,
            synthetic_app=synthetic_app,
            model_calls=model_calls,
            external_network_calls=external_network_calls,
            save_healed_to=(str(save_healed_to) if save_healed_to else None),
        )
        retained_without_manifest = (
            existing is None and self.store.has_durable_artifacts()
        )
        if retained_without_manifest:
            raise StateDiverged(
                "the run directory contains durable evidence without its run "
                "manifest; use a new run directory"
            )
        if resume_existing:
            if existing is None:
                raise StateDiverged(
                    "durable resume lost the exact retained run manifest"
                )
            if (
                existing.schema_version != 2
                or existing.run_id != run_id
                or not existing.namespace_id
                or existing.canonical_run_dir != str(Path(run_dir).resolve())
                or existing.workflow_name != workflow_name
                or Path(existing.bundle_dir).resolve() != self.bundle_dir
                or existing.params != params
                or existing.idempotency_key != idempotency_key
                or existing.worklists != worklists
                or existing.governed_authorization != governed_authorization
                or existing.delivery_authority_kind != delivery_authority_kind
                or existing.remote_delivery_run_id != remote_delivery_run_id
                or existing.managed_dispatch_binding_sha256
                != managed_dispatch_binding_sha256
            ):
                raise StateDiverged(
                    "durable resume does not match the exact version-2 retained "
                    "run manifest"
                )
            authority_record = self._authority.validate(existing)
            self._authority_digest = authority_record.progress_digest
            self._manifest = existing.model_copy(deep=True)
            self._manifest_digest = self.store.model_digest(existing)
            active_pause = self.store.read_pending()
            self._active_pause_digest = self.store.model_digest(active_pause)
            # Preserve the original manifest and its creation time. The resume
            # admission already bound its exact serialized form.
            return
        if existing is not None:
            raise StateDiverged(
                "the run directory already contains a durable run; use the "
                "authenticated resume API or choose a new run directory"
            )
        self.store.write_fresh_manifest(manifest)
        authority_record = self._authority.validate(manifest)
        self._authority_digest = authority_record.progress_digest
        self._manifest = manifest.model_copy(deep=True)
        self._manifest_digest = self.store.model_digest(manifest)
        self._active_pause_digest = self.store.model_digest(None)

    def _sync_authority(self) -> None:
        """Commit one trusted local mutation to the external monotonic record."""

        from openadapt_flow.runtime.durable.approval import approval_pause_digest
        from openadapt_flow.runtime.durable.continuation import (
            current_continuation_token,
        )

        pending = self.store.read_pending()
        token = current_continuation_token()
        if token is not None:
            # The continuation guard advances local evidence and the external
            # delivery fence together after the immutable checkpoint/pause is
            # durable. Advancing here could acknowledge only an audit-manifest
            # write before its action proof exists.
            return
        phase: Literal["active", "paused", "continuing"] = (
            "paused" if pending is not None else "active"
        )
        self._authority_digest = self._authority.advance(
            self._manifest,
            expected_progress_digest=self._authority_digest,
            phase=phase,
            pause_binding_sha256=(
                approval_pause_digest(pending) if pending is not None else ""
            ),
            attempt_id="",
            owner_nonce_sha256="",
        )

    @property
    def started_at(self) -> str:
        """Return the start of the complete logical run across resumed legs."""

        return self._manifest.created_at

    def update_audit_evidence(
        self,
        *,
        screenshots_may_leave_box: bool,
        model_calls: int,
        external_network_calls: Literal["none", "observed", "unknown"],
    ) -> None:
        """Persist cumulative evidence shared by every leg of one run."""

        self.store.validate_namespace(self._manifest)
        updated = self._manifest.model_copy(
            update={
                "screenshots_may_leave_box": (
                    self._manifest.screenshots_may_leave_box
                    or screenshots_may_leave_box
                ),
                "model_calls": model_calls,
                "external_network_calls": external_network_calls,
            }
        )
        self.store.cas_manifest(self._manifest_digest, updated)
        self._manifest = updated.model_copy(deep=True)
        self._manifest_digest = self.store.model_digest(updated)
        from openadapt_flow.runtime.durable.continuation import (
            current_continuation_token,
        )

        if current_continuation_token() is None:
            self._sync_authority()

    def _after_active_pause(self, checkpoint: _CheckpointT) -> _CheckpointT:
        """Stamp a checkpoint written while a pause is active after that pause.

        Resume requires such a checkpoint to be newer than the pause; the wall
        clock alone can't guarantee it when it steps backward.
        """

        if self._active_pause_digest == self.store.model_digest(None):
            return checkpoint
        active = self.store.read_pending()
        if active is None:
            return checkpoint
        # An exact retry keeps the stamp its first write chose, so the store's
        # idempotent rewrite still matches; a changed payload is still refused.
        retained: Optional[RunCheckpoint | ProgramCheckpoint]
        if isinstance(checkpoint, ProgramCheckpoint):
            retained = next(
                (
                    c
                    for c in self.store.program_checkpoints()
                    if c.seq == checkpoint.seq
                ),
                None,
            )
        else:
            retained = next(
                (
                    c
                    for c in self.store.checkpoints()
                    if c.step_index == checkpoint.step_index
                ),
                None,
            )
        if retained is not None and retained == checkpoint.model_copy(
            update={"created_at": retained.created_at}
        ):
            return checkpoint.model_copy(update={"created_at": retained.created_at})
        return checkpoint.model_copy(
            update={"created_at": _now_after(checkpoint.created_at, active.created_at)}
        )

    def arm_first_local_delivery(
        self,
        step_index: int,
        step: Step,
        params: dict[str, RuntimeParamScalar],
        *,
        actuation: Literal["gui", "api"],
    ) -> str:
        """Commit the exact linear cursor before its first consequential edge."""

        from openadapt_flow.runtime.durable.continuation import (
            current_continuation_token,
        )

        try:
            require_current_local_delivery_owner(self.store.run_dir)
            if (
                self._manifest.delivery_authority_kind != "customer_local"
                or current_continuation_token() is not None
                or params != self._manifest.params
                or self.store.read_pending() is not None
                or self._active_pause_digest != self.store.model_digest(None)
            ):
                raise FirstLocalDeliveryHeld(
                    "the exact first-leg cursor is unavailable"
                )
            checkpoints = self.store.checkpoints()
            last = checkpoints[-1] if checkpoints else None
            if len(checkpoints) != step_index or (
                last is not None
                and (
                    last.next_step_index != step_index
                    or last.run_id != self.run_id
                    or last.bundle_version != self.bundle_version
                    or last.params != params
                )
            ):
                raise FirstLocalDeliveryHeld(
                    "verified progress does not match this edge"
                )
            authority = self._authority.validate(self._manifest)
            if authority.progress_digest != self._authority_digest:
                raise FirstLocalDeliveryHeld("the durable run progress changed")
            pending = PendingEscalation(
                run_id=self.run_id,
                workflow_name=self.workflow_name,
                step_index=step_index,
                step_id=step.id,
                intent=step.intent,
                category="delivery_uncertain",
                reason="the first local delivery may have started; never resend it",
                proposed_options=[FIRST_LOCAL_RECONCILE_OPTION],
                resume_from_index=step_index,
                resume_from_step_id=last.step_id if last is not None else None,
                params=dict(params),
                delivery_uncertainty=ActionDeliveryUncertainty(
                    operation=FIRST_LOCAL_DELIVERY,
                    native=actuation == "gui",
                    observed_at=_utc_now(),
                    cause_type=FIRST_LOCAL_DELIVERY_CAUSE,
                ),
                created_at=_now_not_before(*(c.created_at for c in checkpoints)),
            )
            self.store.cas_pending(self._active_pause_digest, pending)
            self._active_pause_digest = self.store.model_digest(pending)
            self._sync_authority()
            return self._active_pause_digest
        except (OSError, StateDiverged, ValueError) as exc:
            raise FirstLocalDeliveryHeld(
                "the write-ahead pause was not committed"
            ) from exc

    def arm_first_local_program_delivery(
        self,
        step: Step,
        cursor: ProgramDeliveryCursor,
        *,
        actuation: Literal["gui", "api"],
    ) -> str:
        """Fence one exact pre-callback interpreter cursor before local input."""
        from openadapt_flow.runtime.durable.continuation import (
            current_continuation_token,
        )

        try:
            require_current_local_delivery_owner(self.store.run_dir)
            fields = cursor.fields()
            if (
                self._manifest.delivery_authority_kind != "customer_local"
                or current_continuation_token() is not None
                or fields["run_id"] != self.run_id
                or fields["workflow_name"] != self.workflow_name
                or fields["bundle_version"] != self.bundle_version
                or fields["step_id"] != step.id
                or self.store.checkpoints()
                or self.store.read_pending() is not None
                or self._active_pause_digest != self.store.model_digest(None)
            ):
                raise FirstLocalDeliveryHeld(
                    "the exact program first-leg cursor is unavailable"
                )
            checkpoints = self.store.program_checkpoints()
            last = checkpoints[-1] if checkpoints else None
            prefix = list(last.transition_history) if last is not None else []
            if (
                len(checkpoints) != fields["program_checkpoint_seq"]
                or (
                    last is not None
                    and (
                        last.seq != len(checkpoints)
                        or last.run_id != self.run_id
                        or last.bundle_version != self.bundle_version
                    )
                )
                or fields["program_parent_history_hash"] != history_hash(prefix)
                or fields["program_history"]
                != [*prefix, *fields["program_history_delta"]]
            ):
                raise FirstLocalDeliveryHeld(
                    "verified program progress does not match this edge"
                )
            authority = self._authority.validate(self._manifest)
            if authority.progress_digest != self._authority_digest:
                raise FirstLocalDeliveryHeld("the durable program progress changed")
            pending = PendingEscalation(
                **cursor.pending_fields(),
                step_index=0,
                intent=step.intent,
                category="delivery_uncertain",
                reason="the first local program delivery may have started; never resend it",
                proposed_options=[FIRST_LOCAL_RECONCILE_OPTION],
                resume_from_step_id=(
                    last.verified_state_id if last is not None else None
                ),
                delivery_uncertainty=ActionDeliveryUncertainty(
                    operation=FIRST_LOCAL_DELIVERY,
                    native=actuation == "gui",
                    observed_at=_utc_now(),
                    cause_type=FIRST_LOCAL_DELIVERY_CAUSE,
                ),
                created_at=_now_not_before(*(c.created_at for c in checkpoints)),
            )
            self.store.cas_pending(self._active_pause_digest, pending)
            self._active_pause_digest = self.store.model_digest(pending)
            self._sync_authority()
            return self._active_pause_digest
        except (OSError, StateDiverged, ValueError) as exc:
            raise FirstLocalDeliveryHeld(
                "the program write-ahead pause was not committed"
            ) from exc

    def _first_local_pause(
        self,
        step_index: int,
        step: Step,
        params: dict[str, RuntimeParamScalar],
        digest: str,
    ) -> PendingEscalation:
        pending = self.store.read_pending()
        if (
            pending is None
            or not is_first_local_delivery(pending.delivery_uncertainty)
            or pending.program
            or pending.run_id != self.run_id
            or pending.step_index != step_index
            or pending.step_id != step.id
            or pending.params != params
            or digest != self._active_pause_digest
            or self.store.model_digest(pending) != digest
        ):
            raise FirstLocalDeliveryHeld("the exact write-ahead pause changed")
        return pending

    def record(
        self,
        step_index: int,
        step: Step,
        result: StepResult,
        params: dict[str, RuntimeParamScalar],
        *,
        workflow: Optional[Workflow] = None,
        transition_observation: Optional["TransitionObservation"] = None,
        active_surface: Optional[str] = None,
        surface_observations: Optional[dict[str, Any]] = None,
        first_local_pause_digest: str = "",
    ) -> None:
        """Persist the durable artifact for one completed step.

        ``result.ok`` -> checkpoint (the resume point advances past this step).
        Otherwise -> a pending escalation capturing the pause. Idempotent: a
        resume that re-verifies a step overwrites its checkpoint rather than
        duplicating it.
        """
        first_local = None
        if first_local_pause_digest:
            first_local = self._first_local_pause(
                step_index, step, params, first_local_pause_digest
            )
            if not result.ok:
                return  # Keep the exact uncertain pause; no retry is authorized.
            uncertainty = first_local.delivery_uncertainty
            assert uncertainty is not None
            if (
                result.effect_verified is not True
                or result.effect_approved_unverified
                or result.skipped
                or result.delivery_attempted is not True
                or (result.actuation == "api") == uncertainty.native
            ):
                raise FirstLocalDeliveryHeld("the delivered effect was not verified")
        if result.ok:
            try:
                checkpoint = verified_checkpoint(
                    run_id=self.run_id,
                    workflow_name=self.workflow_name,
                    bundle_version=self.bundle_version,
                    step_index=step_index,
                    step=step,
                    result=result,
                    params=params,
                    governed_authorization=self.governed_authorization,
                    active_surface=active_surface,
                    surface_observations=surface_observations,
                )
                if first_local is not None:
                    checkpoint = checkpoint.model_copy(
                        update={
                            "first_local_pause_sha256": approval_pause_digest(
                                first_local
                            )
                        }
                    )
                self.store.write_checkpoint(self._after_active_pause(checkpoint))
                self._sync_authority()
            except (OSError, StateDiverged, ValueError) as exc:
                if first_local is not None:
                    raise FirstLocalDeliveryHeld(
                        "the exact result checkpoint was not committed"
                    ) from exc
                raise
            # Keep an approved/continuing pause as the crash-restart anchor.
            # Terminal completion or a later halt consumes/replaces it by CAS.
            return

        if result.failure_category == "continuation_preempted":
            # The shared continuation coordinator retained the exact approved
            # pause so the winning Reject request can make it terminal.
            return

        # A consequential step that was delivered but did not end verified
        # may have written its record (the read-back timed out, or refuted a
        # write that landed late). Mark the pause delivery-uncertain so an
        # ordinary resume reconciles instead of sending the save again.
        category, options = classify_halt(step, result)
        if result.delivery_uncertainty is None:
            result.delivery_uncertainty = post_delivery_uncertainty(step, result)
            if result.delivery_uncertainty is not None:
                options = _without_plain_resume(options)

        # HALT: durably pause instead of just dying. Resume from the last
        # verified checkpoint (0 when nothing verified yet).
        checkpoints = self.store.checkpoints()
        last = checkpoints[-1] if checkpoints else None
        resume_from = last.next_step_index if last is not None else 0
        pending = PendingEscalation(
            run_id=self.run_id,
            workflow_name=self.workflow_name,
            step_index=step_index,
            step_id=step.id,
            intent=step.intent,
            category=category,
            reason=result.error or "",
            detail=list(result.effect_results or []),
            proposed_options=options,
            resume_from_index=resume_from,
            resume_from_step_id=(last.step_id if last is not None else None),
            params=dict(params),
            delivery_uncertainty=result.delivery_uncertainty,
            # A person's "Don't save" ends the item for good.
            status="rejected" if category == "item_declined" else "pending",
            created_at=_now_not_before(*(c.created_at for c in checkpoints)),
        )
        self.store.cas_pending(self._active_pause_digest, pending)
        self._active_pause_digest = self.store.model_digest(pending)
        if workflow is not None:
            from openadapt_flow.runtime.durable.attended import (
                issue_attended_capability,
            )

            try:
                issue_attended_capability(
                    self.store.run_dir,
                    store=self.store,
                    pending=pending,
                    workflow=workflow,
                    result=result,
                    transition_observation=transition_observation,
                )
            except BundleIntegrityError:
                # The pause is still the safe terminal state for this leg. Do
                # not turn a detected bundle mutation into a runtime crash, and
                # do not mint new operator authority for the mutated bundle.
                pass
        self._sync_authority()

    # -- pipelined read-back (a deferred record check) -----------------------

    def record_deferred_readback(
        self,
        step_index: int,
        step: Step,
        result: StepResult,
        params: dict[str, RuntimeParamScalar],
        *,
        actuation: Literal["gui", "api"],
        before: dict[str, Any],
        active_surface: Optional[str] = None,
        surface_observations: Optional[dict[str, Any]] = None,
        first_local_pause_digest: str = "",
    ) -> None:
        """Persist a sent save whose record check runs alongside the next item.

        The save was sent and its record check hasn't run yet, so this writes
        a pause, not a checkpoint: the pause carries the deferred check and
        ``delivery_uncertainty``. An ordinary resume can then never repeat the
        save, and a resume re-runs only the check. :meth:`settle_deferred_readback`
        replaces the pause with the verdict.
        """

        first_local = (
            self._first_local_pause(step_index, step, params, first_local_pause_digest)
            if first_local_pause_digest
            else None
        )
        if self.store.key is None:
            raise StateDiverged(
                "a deferred record check holds record rows, so the durable "
                "store must be encrypted"
            )
        checkpoints = self.store.checkpoints()
        last = checkpoints[-1] if checkpoints else None
        resume_from = last.next_step_index if last is not None else 0
        if resume_from != step_index:
            raise StateDiverged(
                "a deferred record check must follow the last verified checkpoint"
            )
        uncertainty = result.delivery_uncertainty or ActionDeliveryUncertainty(
            operation="deferred_readback",
            native=False,
            observed_at=_utc_now(),
            cause_type="DeferredReadback",
        )
        if first_local is not None:
            marked = first_local.delivery_uncertainty
            assert marked is not None
            if marked.native != (actuation == "gui"):
                raise FirstLocalDeliveryHeld("the deferred effect uses another route")
            uncertainty = marked
        pending = PendingEscalation(
            run_id=self.run_id,
            workflow_name=self.workflow_name,
            step_index=step_index,
            step_id=step.id,
            intent=step.intent,
            category="readback_pending",
            reason=(
                "the save was sent and its record check is running alongside "
                "the next item; a resume re-runs only the check and never sends "
                "the save again"
            ),
            detail=list(result.effect_results or []),
            proposed_options=["resume (re-runs the record check only)"],
            resume_from_index=resume_from,
            resume_from_step_id=(last.step_id if last is not None else None),
            params=dict(params),
            delivery_uncertainty=uncertainty,
            deferred_readback=DeferredReadback(
                step_index=step_index,
                step_id=step.id,
                actuation=actuation,
                before=dict(before),
                result=result.model_copy(deep=True),
                active_surface=active_surface,
                surface_observations=dict(surface_observations or {}),
            ),
            created_at=_now_not_before(*(c.created_at for c in checkpoints)),
        )
        try:
            self.store.cas_pending(self._active_pause_digest, pending)
            self._active_pause_digest = self.store.model_digest(pending)
            self._sync_authority()
        except (OSError, StateDiverged, ValueError) as exc:
            if first_local is not None:
                raise FirstLocalDeliveryHeld(
                    "the deferred effect was not committed"
                ) from exc
            raise

    def settle_deferred_readback(
        self,
        step_index: int,
        step: Step,
        result: StepResult,
        params: dict[str, RuntimeParamScalar],
        *,
        workflow: Optional[Workflow] = None,
        active_surface: Optional[str] = None,
        surface_observations: Optional[dict[str, Any]] = None,
    ) -> None:
        """Replace a deferred record check's pause with its verdict.

        A confirmed check writes the save's checkpoint, then consumes the
        pause. Any other verdict becomes an ordinary reconciliation pause that
        keeps ``delivery_uncertainty``, so the save is still never repeated.
        """

        current = self.store.read_pending()
        if (
            current is None
            or current.deferred_readback is None
            or current.step_index != step_index
            or self.store.model_digest(current) != self._active_pause_digest
        ):
            raise StateDiverged(
                "the deferred record check's durable pause changed before it settled"
            )
        first_local_digest = (
            self._active_pause_digest
            if is_first_local_delivery(current.delivery_uncertainty)
            else ""
        )
        if result.ok:
            self.record(
                step_index,
                step,
                result,
                params,
                workflow=workflow,
                active_surface=active_surface,
                surface_observations=surface_observations,
                first_local_pause_digest=first_local_digest,
            )
            self.complete()
            self._sync_authority()
            return
        if result.delivery_uncertainty is None:
            result.delivery_uncertainty = current.delivery_uncertainty
        self.record(
            step_index,
            step,
            result,
            params,
            workflow=workflow,
            active_surface=active_surface,
            surface_observations=surface_observations,
            first_local_pause_digest=first_local_digest,
        )

    # -- Phase-2 program (state-machine) durability --------------------------

    def record_program_checkpoint(
        self, checkpoint: ProgramCheckpoint, *, first_local_pause_digest: str = ""
    ) -> None:
        """Persist one verified-state interpreter checkpoint (Phase-2 program).

        Called by the program interpreter after each ``action`` state that
        VERIFIED (identity + effects + postconditions). The checkpoint captures
        the whole interpreter state (frame stack, loop cursors, bound params,
        completed effect keys) so a resume RESTORES the interpreter rather than
        translating to a step index. Idempotent per ``seq``."""
        if checkpoint.run_id != self.run_id:
            raise StateDiverged(
                "the program checkpoint does not match the active run identity"
            )
        if first_local_pause_digest:
            try:
                require_current_local_delivery_owner(self.store.run_dir)
                pending = self.store.read_pending()
                if (
                    pending is None
                    or not pending.program
                    or pending.delivery_uncertainty is None
                    or not is_first_local_delivery(pending.delivery_uncertainty)
                    or self.store.model_digest(pending) != first_local_pause_digest
                    or self._active_pause_digest != first_local_pause_digest
                    or ProgramDeliveryCursor.from_pending(
                        pending, bundle_version=self.bundle_version
                    )
                    != ProgramDeliveryCursor.from_checkpoint(checkpoint)
                    or checkpoint.delivery_attempted is not True
                    or not checkpoint.new_effect_keys
                    or not checkpoint.new_effect_evidence
                    or checkpoint.new_unverified_effect_keys
                    or checkpoint.new_unverified_effects
                    or checkpoint.skipped
                    or checkpoint.attended_transition is not None
                    or checkpoint.attended_capability_digest is not None
                    or checkpoint.delivery_uncertainty is not None
                    or (checkpoint.actuation == "api")
                    == pending.delivery_uncertainty.native
                ):
                    raise FirstLocalDeliveryHeld(
                        "the exact program delivery result was not verified"
                    )
                checkpoint = checkpoint.model_copy(
                    update={"first_local_pause_sha256": approval_pause_digest(pending)}
                )
            except (ValueError, TypeError, StateDiverged, OSError):
                raise FirstLocalDeliveryHeld(
                    "the exact program checkpoint cursor could not be validated"
                ) from None
        try:
            self.store.write_program_checkpoint(self._after_active_pause(checkpoint))
            self._sync_authority()
        except (OSError, StateDiverged, ValueError) as exc:
            if first_local_pause_digest:
                raise FirstLocalDeliveryHeld(
                    "the exact program result checkpoint was not committed"
                ) from exc
            raise
        # Keep the old pause as the restart anchor until terminal completion or
        # a replacement halt is durably committed.

    def record_program_halt(
        self,
        *,
        state_id: str,
        intent: str,
        result: StepResult,
        params: dict[str, RuntimeParamScalar],
        workflow: Optional[Workflow] = None,
        transition_observation: Optional["TransitionObservation"] = None,
        program_frames: Optional[list[GraphFrame]] = None,
        program_checkpoint_seq: int = 0,
        program_history_hash: str = "",
        program_history_delta: Optional[list[str]] = None,
        program_transition_evidence_delta: Optional[
            list[ProgramTransitionEvidence]
        ] = None,
        business_decision_evidence_delta: Optional[
            list[BusinessDecisionEvidence]
        ] = None,
        program_exception_evidence_delta: Optional[
            list[ProgramExceptionEvidence]
        ] = None,
        program_parent_history_hash: str = "",
        program_history: Optional[list[str]] = None,
    ) -> None:
        """Persist a durable PROGRAM pause (the interpreter HALTED for a human).

        Mirrors :meth:`record` for the state machine: classify WHY it paused,
        propose operator options, and point the resume at the last verified
        interpreter checkpoint (``ProgramCheckpoint``, restored from ``run_dir``
        by :func:`~.resume.resume`). ``resume_from_index``/``resume_from_step_id``
        do NOT apply to a program run (the resume point is an interpreter state,
        not a step index), so they are left at their defaults; ``program=True``
        marks the pause as a state-machine pause."""
        if result.failure_category == "continuation_preempted":
            return
        program_checkpoints = self.store.program_checkpoints()
        last = program_checkpoints[-1] if program_checkpoints else None
        category, options = classify_halt(None, result)
        if result.delivery_uncertainty is None:
            # As for a linear step: a sent save that didn't end verified may
            # have landed, so the pause reconciles instead of repeating it.
            result.delivery_uncertainty = post_delivery_uncertainty(
                _program_pause_step(workflow, state_id, program_frames), result
            )
            if result.delivery_uncertainty is not None:
                options = _without_plain_resume(options)
        pending = PendingEscalation(
            run_id=self.run_id,
            workflow_name=self.workflow_name,
            step_index=0,
            step_id=state_id,
            intent=intent,
            state_id=state_id,
            category=category,
            reason=result.error or "",
            detail=list(result.effect_results or []),
            proposed_options=options,
            resume_from_step_id=(last.verified_state_id if last is not None else None),
            params=dict(params),
            program=True,
            program_frames=list(program_frames or []),
            program_checkpoint_seq=program_checkpoint_seq,
            program_history_hash=program_history_hash,
            program_history_delta=list(program_history_delta or []),
            program_transition_evidence_delta=list(
                program_transition_evidence_delta or []
            ),
            business_decision_evidence_delta=list(
                business_decision_evidence_delta or []
            ),
            program_exception_evidence_delta=list(
                program_exception_evidence_delta or []
            ),
            program_parent_history_hash=program_parent_history_hash,
            program_history=list(program_history or []),
            delivery_uncertainty=result.delivery_uncertainty,
            status="rejected" if category == "item_declined" else "pending",
            created_at=_now_not_before(*(c.created_at for c in program_checkpoints)),
        )
        self.store.cas_pending(self._active_pause_digest, pending)
        self._active_pause_digest = self.store.model_digest(pending)
        issue_operational_capability = True
        if workflow is not None and pending.program_frames:
            leaf = pending.program_frames[-1]
            graph = (
                workflow.program
                if leaf.graph_id == "__program__"
                else workflow.subflows.get(leaf.graph_id)
            )
            pause_state = graph.states.get(leaf.state_id) if graph is not None else None
            issue_operational_capability = not (
                pause_state is not None
                and pause_state.kind is StateKind.BUSINESS_DECISION
            )
        if workflow is not None and issue_operational_capability:
            from openadapt_flow.runtime.durable.attended import (
                issue_attended_capability,
            )

            try:
                issue_attended_capability(
                    self.store.run_dir,
                    store=self.store,
                    pending=pending,
                    workflow=workflow,
                    result=result,
                    transition_observation=transition_observation,
                )
            except BundleIntegrityError:
                # Preserve the durable halt, but never issue attended mutation
                # authority against a bundle that no longer matches its seal.
                pass
        elif workflow is not None:
            from openadapt_flow.runtime.durable.attended import (
                AttendedActionRefused,
                AttendedActionStore,
            )

            try:
                AttendedActionStore(self.store.run_dir).retire_current()
            except AttendedActionRefused:
                # The exact pause digest already makes an obsolete capability
                # unusable. Preserve the safe halt if a damaged old capability
                # cannot be archived for display cleanup.
                pass
        self._sync_authority()

    def pause_digest(self) -> str:
        """Digest of the pause on disk now (of None when there is none)."""

        return self.store.model_digest(self.store.read_pending())

    def consume_pause(self, digest: str) -> None:
        """Remove the pause on disk only if it is exactly ``digest``.

        A durable API span writes a delivery-uncertain pause before its first
        request (its write-ahead). Once the save's checkpoint is persisted, that
        pause has done its job. Any other pause (a deferred record check, a
        person's decision, another leg's) is left alone.
        """

        current = self.store.read_pending()
        if current is None or self.store.model_digest(current) != digest:
            return
        if self._active_pause_digest != digest:
            return
        self.store.cas_pending(digest, None)
        self._active_pause_digest = self.store.model_digest(None)
        self._sync_authority()

    def complete(self, run_dir: Optional[Path] = None) -> None:
        """Consume only the exact pause that this successful leg admitted:
        in ``run_dir`` when given (the physical run a receipt lock pinned,
        :meth:`CheckpointStore.bound_to`), never in a directory put at the
        run's name meanwhile."""

        store = self.store if run_dir is None else self.store.bound_to(run_dir)
        current = store.read_pending()
        if current is None:
            if self._active_pause_digest != store.model_digest(None):
                raise StateDiverged(
                    "the durable pause disappeared before terminal commit"
                )
            return
        store.cas_pending(self._active_pause_digest, None)
        self._active_pause_digest = store.model_digest(None)


def resumed_step_results(
    run_dir: Path | str,
    workflow: Workflow,
    resume_from: int,
    *,
    key: Optional[str] = None,
    checkpoints: Optional[list[RunCheckpoint]] = None,
    run_id: Optional[str] = None,
) -> list[StepResult]:
    """Synthesize ``StepResult``s for the already-verified steps of a resume.

    A resume skips steps ``[0, resume_from)`` -- they were verified in the
    original run and must NOT re-execute (never re-perform a confirmed write).
    But the report's ``success`` accounting counts one result per step, so we
    reconstruct their results from the persisted checkpoints. A missing,
    reordered, or mismatched checkpoint refuses the resume. The runtime never
    invents verified success from the workflow definition.
    """
    from openadapt_flow.runtime.durable.approval import StateDiverged

    if resume_from < 0 or resume_from > len(workflow.steps):
        raise StateDiverged("the linear resume cursor is outside the workflow")
    if checkpoints is None:
        store = CheckpointStore(run_dir, key=key)
        manifest = store.read_manifest()
        if manifest is None or not manifest.run_id:
            raise StateDiverged(
                "the linear resume lacks exact verified checkpoint run identity"
            )
        checkpoints = store.checkpoints()
        run_id = manifest.run_id
    if not run_id:
        raise StateDiverged(
            "the linear resume lacks exact verified checkpoint run identity"
        )
    by_index = {c.step_index: c for c in checkpoints}
    results: list[StepResult] = []
    for index in range(resume_from):
        checkpoint = by_index.get(index)
        step = workflow.steps[index]
        if (
            checkpoint is None
            or checkpoint.run_id != run_id
            or checkpoint.workflow_name != workflow.name
            or checkpoint.step_index != index
            or checkpoint.next_step_index != index + 1
            or checkpoint.step_id != step.id
        ):
            raise StateDiverged(
                "the linear resume cursor lacks an exact verified checkpoint "
                f"for step {index}"
            )
        results.append(
            StepResult(
                step_id=step.id,
                intent=step.intent,
                ok=True,
                risk=step.risk,
                risk_explanation=step.risk_explanation,
                risk_review_required=step.risk_review_required,
                skipped=checkpoint.skipped,
                effect_verified=checkpoint.effect_verified,
                effect_approved_unverified=checkpoint.effect_approved_unverified,
                effect_contract_hashes=list(checkpoint.effect_contract_hashes),
                effect_evidence=list(checkpoint.effect_evidence),
                identity=checkpoint.identity,
                input_verified=checkpoint.input_verified,
                starting_state_settled=checkpoint.starting_state_settled,
                delivery_attempted=checkpoint.delivery_attempted,
                delivery_receipt=checkpoint.delivery_receipt,
                drag_end_resolution=checkpoint.drag_end_resolution,
                fresh_actuation_events=list(checkpoint.fresh_actuation_events),
                before_png=checkpoint.before_png,
                postconditions_ok=checkpoint.postconditions_ok,
                actuation=checkpoint.actuation,
                delivery_uncertainty=checkpoint.delivery_uncertainty,
                resolution=checkpoint.resolution,
                drift_oracle_calls=checkpoint.drift_oracle_calls,
                heal=checkpoint.heal,
                surface=checkpoint.surface,
                error=None,
            )
        )
    return results
