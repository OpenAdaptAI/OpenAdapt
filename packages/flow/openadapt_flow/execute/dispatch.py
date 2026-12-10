"""Dispatch an admitted Execute request to the local openadapt-flow runner.

The customer runner is this process. Synthetic admissions (used by tests and
demo seeding) never launch a browser. A digest-pinned compiled bundle is
replayed in-process or via the governed deployment config under the standard
profile.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Optional

from openadapt_types.execute import (
    EffectStrengthV1,
    ExecuteRequestV1,
    ExecuteTerminalOutcomeV1,
)

from openadapt_flow.execute.models import AdmittedBundle

Runner = Callable[["AdmittedBundle", "ExecuteRequestV1", Path], "DispatchResult"]
#: How long a non-web bundle's child run may take before it counts as stuck.
SURFACE_RUN_TIMEOUT_S = 1800.0


class DispatchError(RuntimeError):
    """Local replay could not run or could not be classified.

    ``pre_effect`` is True only for an error raised before any browser or
    replay started, when no business effect is possible. Every other dispatch
    error may follow a write, so the service maps it to
    ``reconciliation_required`` instead of ``failed_platform``.

    ``demo_app`` is True when the replay had already been sent to the bundled
    demo app: the fault's seal is signed with the demo key, like a result.
    """

    def __init__(
        self, message: str, *, pre_effect: bool = False, demo_app: bool = False
    ) -> None:
        super().__init__(message)
        self.pre_effect = pre_effect
        self.demo_app = demo_app


@dataclass(frozen=True)
class DispatchResult:
    """Closed projection of a local run onto the Execute receipt contract."""

    outcome: ExecuteTerminalOutcomeV1
    authorization_passed: bool
    identity_passed: bool
    postcondition_passed: bool
    effect_passed: bool
    minimum_effect_strength: EffectStrengthV1
    observed_effect_strength: EffectStrengthV1 | None
    model_used: bool
    external_network_used: bool
    delivery_uncertain: bool
    compensation_effect_verified: bool
    workflow_digest: str
    evidence_digest: str
    #: The run was on the worker's bundled demo app (a synthetic projection or
    #: an in-process replay on the bundled demo app). Its seal is signed with the demo key.
    demo_app: bool = False


def default_runner(
    admission: AdmittedBundle,
    request: ExecuteRequestV1,
    run_dir: Path,
    *,
    deployment: Optional[Path] = None,
) -> DispatchResult:
    """Run synthetic projection or local governed replay.

    ``deployment`` is the deployment file (``serve-execute --config``) a
    bundle runs under when its admission names none.
    """

    if admission.synthetic and admission.target_url:
        # A synthetic outcome describes the demo app, never another target.
        raise DispatchError(
            "a synthetic admission can't name a target_url; nothing was executed",
            pre_effect=True,
        )
    if admission.synthetic:
        return synthetic_runner(admission, request)
    if not admission.bundle_dir:
        raise DispatchError(
            "non-synthetic admission is missing bundle_dir; nothing was executed",
            pre_effect=True,
        )
    return live_replay(admission, request, run_dir, deployment=deployment)


def synthetic_runner(
    admission: AdmittedBundle, request: ExecuteRequestV1
) -> DispatchResult:
    """Project synthetic tutorial outcomes without a browser.

    Honest environment: ``verified`` at independent-system strength.
    Banner-lie / ``break_it`` environment: the screen postcondition passes,
    the independent store does not, and the outcome is
    ``reconciliation_required`` at $0. That is the tutorial ``--break-it``
    classification, not a production Seal.
    """

    strength = EffectStrengthV1(request.minimum_effect_strength)
    if admission.break_it or _request_break_it(request):
        result = _result(
            outcome=ExecuteTerminalOutcomeV1.RECONCILIATION_REQUIRED,
            authorization_passed=True,
            identity_passed=True,
            postcondition_passed=True,
            effect_passed=False,
            minimum_effect_strength=strength,
            observed_effect_strength=None,
            delivery_uncertain=True,
            workflow_digest=request.workflow_digest,
            evidence_tag="synthetic-banner-lie",
        )
        return replace(result, demo_app=True)
    result = _result(
        outcome=ExecuteTerminalOutcomeV1.VERIFIED,
        authorization_passed=True,
        identity_passed=True,
        postcondition_passed=True,
        effect_passed=True,
        minimum_effect_strength=strength,
        observed_effect_strength=EffectStrengthV1.INDEPENDENT_SYSTEM_OF_RECORD,
        delivery_uncertain=False,
        workflow_digest=request.workflow_digest,
        evidence_tag="synthetic-verified",
    )
    return replace(result, demo_app=True)


def live_replay(
    admission: AdmittedBundle,
    request: ExecuteRequestV1,
    run_dir: Path,
    *,
    deployment: Optional[Path] = None,
) -> DispatchResult:
    """Replay a compiled bundle under the standard profile.

    A web bundle replays in this process. A bundle recorded on any other
    surface (Windows, macOS, Linux, RDP, Citrix) runs through the governed
    ``openadapt-flow run BUNDLE --config DEPLOYMENT`` path, which builds the
    deployment's backend, in a child process; its run report is projected
    the same way.

    In this process the reference worker replays only on the demo app it
    serves itself: its runner resets and reads that app's store. An admission
    naming another target is refused before anything runs; such a bundle runs
    through ``openadapt-flow run BUNDLE --config deploy.yaml``, which reads the
    app's own deployment config.
    """

    if admission.target_url:
        raise DispatchError(
            "the reference Execute worker replays only on its bundled demo app; "
            f"it does not drive {admission.target_url!r}. Run this bundle with "
            "`openadapt-flow run BUNDLE --config deploy.yaml` or `openadapt-flow "
            "connector run`. Nothing was executed.",
            pre_effect=True,
        )
    bundle = Path(admission.bundle_dir or "")
    if not bundle.is_dir():
        raise DispatchError(
            f"admitted bundle_dir is missing: {bundle}", pre_effect=True
        )

    from openadapt_flow.ir import Workflow
    from openadapt_flow.jit.lifecycle import DraftNotAdmitted, ensure_runnable
    from openadapt_flow.tutorial import run_demo_workflow_replay

    try:
        # A JIT draft is refused before anything runs. Replayer.run checks
        # again; this check reports the refusal as pre-effect.
        ensure_runnable(bundle)
    except DraftNotAdmitted as exc:
        raise DispatchError(str(exc), pre_effect=True) from None
    try:
        workflow = Workflow.load(bundle)
        run_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise DispatchError(
            f"admitted bundle could not be loaded: {type(exc).__name__}",
            pre_effect=True,
        ) from exc
    from openadapt_flow.emit.skill import bundle_surface

    surface = bundle_surface(workflow)
    if surface != "web":
        chosen = admission.deployment or deployment
        return _surface_replay(
            bundle,
            workflow,
            surface,
            Path(chosen) if chosen else None,
            request,
            run_dir,
            authority=admission.qualification_authority_file,
        )
    if admission.deployment is not None:
        return _surface_replay(
            bundle,
            workflow,
            surface,
            Path(admission.deployment),
            request,
            run_dir,
            authority=admission.qualification_authority_file,
        )
    # From here the run is on the demo app the worker serves itself, so any
    # fault below is about that app too and carries ``demo_app``.
    try:
        report = run_demo_workflow_replay(
            workflow=workflow,
            bundle_dir=bundle,
            run_dir=run_dir,
            break_it=admission.break_it,
        )
        result = project_run_report(report, workflow_digest=request.workflow_digest)
    except DispatchError as exc:
        exc.demo_app = True
        raise
    except Exception as exc:
        # The replay may have dispatched a write before it failed.
        raise DispatchError(
            f"local replay failed: {exc}", pre_effect=False, demo_app=True
        ) from exc
    return replace(result, demo_app=True)


def _surface_replay(
    bundle: Path,
    workflow: Any,
    surface: str,
    deployment: Optional[Path],
    request: ExecuteRequestV1,
    run_dir: Path,
    *,
    authority: Optional[str] = None,
) -> DispatchResult:
    """Run a non-web bundle through ``openadapt-flow run --config``.

    Refused before anything runs when no deployment file is named, when it
    can't be loaded, when its backend is not the surface the bundle was
    recorded on, or when the admission names no
    ``qualification_authority_file`` (Standard actuation needs one). The
    child re-runs the whole admission gate under that authority, pinned to
    the content digest of the bundle loaded here (as the web path does, the
    admission's ``workflow_digest`` is the request's, not re-derived from the
    bundle). Its ``report.json`` is the only result read: a child that leaves
    none, or does not finish in ``SURFACE_RUN_TIMEOUT_S``, may have written,
    so that is an error after dispatch, never "nothing ran". Error text never
    carries the deployment's or the child's own words, which can hold
    credentials or entered values.
    """

    import os
    import subprocess
    import sys

    from openadapt_flow.backends.factory import _normalize_kind
    from openadapt_flow.deployment import load_deployment
    from openadapt_flow.ir import RunReport

    if deployment is None:
        raise DispatchError(
            f"this bundle was recorded on {surface!r}; name the deployment "
            "file for that surface with `serve-execute --config deploy.yaml` "
            "or the admission's `deployment`. Nothing was executed.",
            pre_effect=True,
        )
    try:
        cfg = load_deployment(deployment)
        kind = _normalize_kind(cfg.backend.kind)
    except Exception as exc:
        raise DispatchError(
            f"deployment file could not be loaded: {type(exc).__name__}",
            pre_effect=True,
        ) from exc
    if kind != _normalize_kind(surface):
        raise DispatchError(
            f"the deployment drives {kind!r}, and this bundle was recorded on "
            f"{surface!r}. Nothing was executed.",
            pre_effect=True,
        )
    digest = getattr(getattr(workflow, "manifest", None), "content_digest", None)
    if not digest:
        raise DispatchError(
            "admitted bundle has no content digest to pin", pre_effect=True
        )
    if not authority:
        raise DispatchError(
            "Standard actuation off the web needs a signed qualification "
            "authority; set the admission's `qualification_authority_file`. "
            "Nothing was executed.",
            pre_effect=True,
        )
    argv = [
        sys.executable,
        "-m",
        "openadapt_flow",
        "run",
        str(bundle),
        "--config",
        str(deployment),
        "--run-dir",
        str(run_dir),
        "--profile",
        "standard",
        "--pin-digest",
        str(digest),
        "--approval-mode",
        "not_gated",
    ]
    argv += ["--qualification-authority-file", str(authority)]
    report_path = run_dir / "report.json"
    try:
        from openadapt_flow.receipt_record import receipt_lock, unlink_in_run

        # Only this run's report may be read back; cleared under the lock a
        # Seal or receipt holds while it signs and publishes the report.
        if run_dir.is_dir():
            with receipt_lock(run_dir) as pinned:
                unlink_in_run(pinned / report_path.name)
    except (OSError, ValueError) as exc:
        raise DispatchError(
            "an earlier run report could not be cleared", pre_effect=True
        ) from exc
    params_file = run_dir.parent / "params.json" if request.parameters else None
    try:
        if params_file is not None:
            try:
                # Owner-only: the inputs may be PHI.
                fd = os.open(params_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(json.dumps(request.parameters))
            except OSError as exc:
                raise DispatchError(
                    f"the run's inputs could not be written: {type(exc).__name__}",
                    pre_effect=True,
                ) from exc
            argv += ["--params-file", str(params_file)]
        try:
            proc = subprocess.run(  # nosec - fixed argv, this process's own env
                argv,
                capture_output=True,
                env=dict(os.environ),
                timeout=SURFACE_RUN_TIMEOUT_S,
            )
        except OSError as exc:
            # The child never started, so nothing can have run.
            raise DispatchError(
                f"local replay could not start: {type(exc).__name__}",
                pre_effect=True,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise DispatchError(
                f"local replay did not finish in {SURFACE_RUN_TIMEOUT_S:.0f} s",
                pre_effect=False,
            ) from exc
    finally:
        if params_file is not None:
            # The inputs may be PHI: they live on disk only while the child runs.
            params_file.unlink(missing_ok=True)
    try:
        report = RunReport.model_validate_json(report_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise DispatchError(
            f"local replay (exit {proc.returncode}) left no readable run report",
            pre_effect=False,
        ) from exc
    return project_run_report(report, workflow_digest=request.workflow_digest)


def project_run_report(report: Any, *, workflow_digest: str) -> DispatchResult:
    """Map a local ``RunReport`` onto the Execute terminal taxonomy."""

    from openadapt_flow.transaction import TransactionOutcome

    txn_raw = getattr(report, "transaction_outcome", None)
    try:
        txn = TransactionOutcome(str(txn_raw)) if txn_raw is not None else None
    except ValueError:
        txn = None
    coarse = str(getattr(report, "execution_outcome", "") or "")
    outcome = _map_outcome(coarse, txn)
    envelope = getattr(report, "outcome_envelope", None)
    auth_ok, ident_ok, post_ok, effect_ok = _contract_booleans(envelope)
    observed = _observed_strength(report)
    delivery_uncertain = bool(
        txn is TransactionOutcome.RECONCILIATION_REQUIRED
        or outcome is ExecuteTerminalOutcomeV1.RECONCILIATION_REQUIRED
    )
    compensation = outcome is ExecuteTerminalOutcomeV1.ROLLED_BACK_VERIFIED
    if outcome is ExecuteTerminalOutcomeV1.VERIFIED and not (
        auth_ok and ident_ok and post_ok and effect_ok and observed is not None
    ):
        # The run reports that the effect landed but cannot prove it with
        # complete contracts. A write may exist, so never claim "no effect".
        outcome = ExecuteTerminalOutcomeV1.RECONCILIATION_REQUIRED
        effect_ok = False
        observed = None
        delivery_uncertain = True
    result = _result(
        outcome=outcome,
        authorization_passed=auth_ok,
        identity_passed=ident_ok,
        postcondition_passed=post_ok,
        effect_passed=effect_ok,
        minimum_effect_strength=_minimum_strength(report),
        observed_effect_strength=observed,
        model_used=int(getattr(report, "model_calls", 0) or 0) > 0,
        external_network_used=int(getattr(report, "model_calls", 0) or 0) > 0,
        delivery_uncertain=delivery_uncertain,
        compensation_effect_verified=compensation,
        workflow_digest=workflow_digest,
        evidence_tag=str(getattr(report, "bundle_content_digest", "") or "run"),
    )
    # A report that says it ran on a synthetic app is signed with the demo
    # key, whichever admission the runner was handling.
    if getattr(report, "synthetic_app", False) is True:
        result = replace(result, demo_app=True)
    return result


def _request_break_it(request: ExecuteRequestV1) -> bool:
    params = request.parameters
    fault = params.get("fault")
    if fault == "optimistic":
        return True
    flag = params.get("break_it")
    return flag is True or flag == "true"


def _map_outcome(coarse: str, txn: Any) -> ExecuteTerminalOutcomeV1:
    """Map a run onto the Execute taxonomy from its transaction outcome only.

    Fail closed. ``halted_before_effect``, ``rejected_policy`` and
    ``failed_platform`` each assert that no business effect happened, so they
    come only from a transaction outcome that the classifier stamped with
    proof of absence. A missing, unknown or contradictory value can't prove
    that, so it maps to ``reconciliation_required``. The coarse outcome never
    stands in for a missing transaction outcome; it can only block VERIFIED.
    """
    from openadapt_flow.transaction import TransactionOutcome

    if not isinstance(txn, TransactionOutcome):
        return ExecuteTerminalOutcomeV1.RECONCILIATION_REQUIRED
    if txn is TransactionOutcome.VERIFIED:
        return (
            ExecuteTerminalOutcomeV1.VERIFIED
            if coarse == "VERIFIED"
            else ExecuteTerminalOutcomeV1.RECONCILIATION_REQUIRED
        )
    mapping = {
        TransactionOutcome.HALTED_BEFORE_EFFECT: (
            ExecuteTerminalOutcomeV1.HALTED_BEFORE_EFFECT
        ),
        # The classifier returns CANCELED only with proof that no effect
        # happened, the same proof HALTED_BEFORE_EFFECT carries.
        TransactionOutcome.CANCELED: ExecuteTerminalOutcomeV1.HALTED_BEFORE_EFFECT,
        TransactionOutcome.REJECTED_POLICY: ExecuteTerminalOutcomeV1.REJECTED_POLICY,
        TransactionOutcome.FAILED_PLATFORM: ExecuteTerminalOutcomeV1.FAILED_PLATFORM,
        TransactionOutcome.ROLLED_BACK: ExecuteTerminalOutcomeV1.ROLLED_BACK_VERIFIED,
        TransactionOutcome.RECONCILIATION_REQUIRED: (
            ExecuteTerminalOutcomeV1.RECONCILIATION_REQUIRED
        ),
        # Execute v1 has no "waiting for a later report": the closest wire
        # value is the one that forbids a retry and asks for a check.
        TransactionOutcome.SAVED_AWAITING_CHECK: (
            ExecuteTerminalOutcomeV1.RECONCILIATION_REQUIRED
        ),
        # The run executed but did not prove its effect. Execute has no
        # "completed, not verified" outcome, and rejected_policy would misstate
        # why the run stopped.
        TransactionOutcome.COMPLETED_UNVERIFIED: (
            ExecuteTerminalOutcomeV1.RECONCILIATION_REQUIRED
        ),
    }
    if txn not in mapping:
        raise DispatchError(f"unmapped transaction outcome: {txn.value}")
    return mapping[txn]


def _contract_booleans(envelope: Any) -> tuple[bool, bool, bool, bool]:
    if envelope is None:
        return False, False, False, False
    required = envelope.required_contracts
    passed = envelope.passed_contracts

    def _exact(name: str) -> bool:
        need = int(getattr(required, name, 0) or 0)
        got = int(getattr(passed, name, 0) or 0)
        if need == 0:
            return True
        return got == need

    return (
        _exact("authorization"),
        _exact("identity"),
        _exact("postcondition"),
        _exact("effect"),
    )


def _observed_strength(report: Any) -> EffectStrengthV1 | None:
    from openadapt_flow.verification import VerificationTier

    mapping = {
        int(VerificationTier.INDEPENDENT_SYSTEM): (
            EffectStrengthV1.INDEPENDENT_SYSTEM_OF_RECORD
        ),
        int(VerificationTier.INDEPENDENT_SESSION): EffectStrengthV1.INDEPENDENT_SESSION,
        int(VerificationTier.PERSISTED_STATE_REACQUISITION): (
            EffectStrengthV1.PERSISTED_STATE_REACQUISITION
        ),
        int(VerificationTier.IMMEDIATE_SCREEN): (
            EffectStrengthV1.IMMEDIATE_SCREEN_CONFIRMATION
        ),
    }
    weakest: int | None = None
    for result in getattr(report, "results", []) or []:
        for evidence in getattr(result, "effect_evidence", []) or []:
            if getattr(evidence, "final_verdict", None) != "confirmed":
                continue
            tier = getattr(evidence, "verification_tier", None)
            if tier is None:
                continue
            value = int(tier)
            weakest = value if weakest is None else max(weakest, value)
    if weakest is None:
        return None
    return mapping.get(weakest)


def _minimum_strength(report: Any) -> EffectStrengthV1:
    from openadapt_flow.verification import VerificationTier

    raw = getattr(report, "governed_minimum_effect_tier", None)
    mapping = {
        int(VerificationTier.INDEPENDENT_SYSTEM): (
            EffectStrengthV1.INDEPENDENT_SYSTEM_OF_RECORD
        ),
        int(VerificationTier.INDEPENDENT_SESSION): EffectStrengthV1.INDEPENDENT_SESSION,
        int(VerificationTier.PERSISTED_STATE_REACQUISITION): (
            EffectStrengthV1.PERSISTED_STATE_REACQUISITION
        ),
        int(VerificationTier.IMMEDIATE_SCREEN): (
            EffectStrengthV1.IMMEDIATE_SCREEN_CONFIRMATION
        ),
    }
    if raw in mapping:
        return mapping[int(raw)]
    return EffectStrengthV1.INDEPENDENT_SYSTEM_OF_RECORD


def _result(
    *,
    outcome: ExecuteTerminalOutcomeV1,
    authorization_passed: bool,
    identity_passed: bool,
    postcondition_passed: bool,
    effect_passed: bool,
    minimum_effect_strength: EffectStrengthV1,
    observed_effect_strength: EffectStrengthV1 | None,
    workflow_digest: str,
    evidence_tag: str,
    model_used: bool = False,
    external_network_used: bool = False,
    delivery_uncertain: bool = False,
    compensation_effect_verified: bool = False,
) -> DispatchResult:
    digest_payload = {
        "authorization_passed": authorization_passed,
        "identity_passed": identity_passed,
        "postcondition_passed": postcondition_passed,
        "effect_passed": effect_passed,
        "evidence_tag": evidence_tag,
        "outcome": outcome.value,
        "workflow_digest": workflow_digest,
    }
    evidence_digest = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
    )
    return DispatchResult(
        outcome=outcome,
        authorization_passed=authorization_passed,
        identity_passed=identity_passed,
        postcondition_passed=postcondition_passed,
        effect_passed=effect_passed,
        minimum_effect_strength=minimum_effect_strength,
        observed_effect_strength=observed_effect_strength,
        model_used=model_used,
        external_network_used=external_network_used,
        delivery_uncertain=delivery_uncertain,
        compensation_effect_verified=compensation_effect_verified,
        workflow_digest=workflow_digest,
        evidence_digest=evidence_digest,
    )
