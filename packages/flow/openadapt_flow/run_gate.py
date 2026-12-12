"""Fail-closed admission gate for governed execution (``openadapt-flow run``).

``replay`` is the permissive DEMO path: it will drive a bundle against an app
with every safety control (certification, identity arming, effect verification,
encryption) left OPTIONAL. Its report is explicitly non-production.

``run`` applies Demo, Standard, or Regulated requirements to this one admission
gate. It is a PURE function of a loaded bundle plus its deployment wiring: it
executes nothing and mutates nothing. It answers one question -- *may this
bundle be executed under the selected profile in this deployment?* -- and
FAILS CLOSED with a structured reason naming every failed requirement.

1. **Certification** -- the bundle passes a required safety policy (default
   ``clinical-write``, or ``--policy``). An uncertified bundle is refused.
2. **Identity coverage** -- every entity-sensitive / consequential action is
   IDENTITY-ARMED. An unarmed consequential action (one that would act with no
   verified target identity) refuses the run; it is never silently proceeded.
3. **Effect coverage** -- every consequential write DECLARES a system-of-record
   effect contract (and none is an unconfirmed / fabricated binding). A write
   that would be verified by the SCREEN only -- because it declares no
   system-of-record effect -- refuses the run.
4. **Effect execution** -- Standard and Regulated require a verifier meeting
   the workflow's declared evidence tier in THIS deployment. Demo and the
   legacy compatibility lane may use exact, bundle-bound approval, but that
   result remains unverified.
5. **Interstitial admission** -- every bundle/runtime interstitial declaration
   is schema-valid, every explicit asset is sealed in the bundle manifest, and
   the exact declaration digest is recorded for authorization binding.
6. **Encryption at rest** -- the bundle's ``workflow.json`` and template crops
   are sealed with AES-256-GCM. A plaintext bundle is refused. Any additional
   plaintext template / screenshot asset is a loud WARNING by default and a
   REFUSAL under ``strict_templates``.
7. **Sealed manifest + version pin** -- the bundle carries an integrity-sealed
   manifest whose digest re-verifies (no post-seal tampering), and any supplied
   version pin (content digest / compiler version) matches. A mismatch refuses.
8. **Subroutine admission** -- a bundle that embeds reusable subroutines
   (``subroutine/<name>/<sha256>`` subflows) is admitted again against the
   CURRENT subroutine library on every run
   (:func:`openadapt_flow.subroutines.admit_for_run`). A certification made
   before a newer version was published does not let the old version run.
   With no library such a bundle is refused. A bundle that embeds none is
   unaffected.

The gate reuses -- never re-implements -- the existing analysis primitives:
policy certification (:func:`openadapt_flow.policy.evaluate_policy`), the
identity-arming predicates (:func:`openadapt_flow.policy.is_identity_armed`),
the effect-contract predicates
(:func:`openadapt_flow.policy.has_system_effect`), and the manifest integrity
check (:func:`openadapt_flow.bundle_validation.verify_integrity`).

Scope: this gate ENFORCES coverage; it does not SYNTHESISE missing contracts
(no effect auto-inference -- that is a separate follow-up). An inadequate bundle
is refused, not repaired.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional

from pydantic import BaseModel, Field

from openadapt_flow import crypto
from openadapt_flow.deployment import DeploymentConfig
from openadapt_flow.execution_profiles import (
    ExecutionProfileContract,
    qualified_effect_requirements,
    required_effect_tier,
)
from openadapt_flow.ir import (
    Interstitial,
    QualifiedEffectRequirement,
    Step,
    Workflow,
)
from openadapt_flow.local_trust import (
    DEFAULT_LOCAL_QUALIFICATION_FILENAME,
    LOCAL_QUALIFICATION_SCHEMA,  # noqa: F401
    configured_trust_dir,
    sign_local_qualification_certificate,  # noqa: F401
    verify_local_qualification_certificate,
)
from openadapt_flow.policy import (
    Policy,
    all_effect_paths_covered,
    executable_actuation_paths,
    has_postcondition_contract,
    has_screen_postcondition,
    has_system_effect,
    has_unconfirmed_effect_binding,
    is_identity_applicable,
    is_identity_armed,
    iter_effect_paths,
    missing_effect_paths,
    path_requires_gui_contracts,
    policy_contract_sha256,
    project_step_safety,
    step_tags,
)
from openadapt_flow.runtime.authorization import (
    GovernedRunAuthorization,
    UnverifiedWriteApproval,
    admitted_api_steps,
    interstitial_declarations_digest,
    runtime_inputs_digest,
)
from openadapt_flow.subroutines import (
    SubroutineLibrary,
    admit_for_run,
    uses_subroutines,
)
from openadapt_flow.traversal import iter_workflow_steps
from openadapt_flow.verification import VerificationTier, verifier_effect_tier

#: Default certifying policy for a regulated run when none is configured.
DEFAULT_POLICY: str = "clinical-write"

#: Default certifying policy when the deployment reads no database or API: the
#: careful person's check (the screen after the save, then the reopened
#: record). The strict record policies also need an idempotency key that only a
#: record connector can carry, so a screen-only customer could never meet them.
SCREEN_ONLY_POLICY: str = "screen-write"

#: ``effects.kind`` values that read the app's screens or sessions, never a
#: database or API.
_SCREEN_ONLY_EFFECT_KINDS = frozenset(
    {
        "",
        "none",
        "onscreen",
        "ui_readback",
        "desktop_readback",
        "desktop-readback",
        "fresh_session",
    }
)


def has_record_connector(
    deployment: DeploymentConfig, api_actuator: object | None = None
) -> bool:
    """Whether this deployment reads (or writes) a system of record directly:
    a database or API effect verifier, any candidate or surface verifier, or
    an API actuator."""

    effects = deployment.effects
    return (
        api_actuator is not None
        or effects.kind.strip().lower() not in _SCREEN_ONLY_EFFECT_KINDS
        or bool(effects.candidates)
        or bool(effects.surfaces)
    )


def default_certifying_policy(
    deployment: DeploymentConfig,
    profile_contract: Optional[ExecutionProfileContract] = None,
    api_actuator: object | None = None,
) -> str:
    """The certifying policy when neither the caller nor the deployment names
    one: :data:`SCREEN_ONLY_POLICY` without a record connector, else the
    profile's default, else :data:`DEFAULT_POLICY`."""

    if not has_record_connector(deployment, api_actuator):
        return SCREEN_ONLY_POLICY
    if profile_contract is not None and profile_contract.default_policy:
        return profile_contract.default_policy
    return DEFAULT_POLICY


# Gate identifiers (stable strings a caller / test can assert on).
GATE_CERTIFICATION = "certification"
GATE_PROFILE = "execution_profile"
GATE_IDENTITY = "identity_coverage"
GATE_EFFECT = "effect_coverage"
GATE_APPROVAL = "approval_fallback"
GATE_INTERSTITIALS = "interstitial_admission"
GATE_ENCRYPTION = "encryption"
GATE_MANIFEST = "manifest_integrity"
GATE_SUBROUTINES = "subroutine_admission"
GATE_LOCAL_QUALIFICATION = "local_qualification"

#: The gates, in the order the report renders them.
GATE_ORDER = (
    GATE_PROFILE,
    GATE_CERTIFICATION,
    GATE_IDENTITY,
    GATE_EFFECT,
    GATE_APPROVAL,
    GATE_INTERSTITIALS,
    GATE_ENCRYPTION,
    GATE_MANIFEST,
    GATE_SUBROUTINES,
    GATE_LOCAL_QUALIFICATION,
)

_GATE_TITLES = {
    GATE_PROFILE: "Execution profile",
    GATE_CERTIFICATION: "Certification",
    GATE_IDENTITY: "Identity coverage",
    GATE_EFFECT: "Effect coverage",
    GATE_APPROVAL: "Approval fallback",
    GATE_INTERSTITIALS: "Interstitial admission",
    GATE_ENCRYPTION: "Encrypted bundle",
    GATE_MANIFEST: "Sealed manifest + version pin",
    GATE_SUBROUTINES: "Subroutine admission",
    GATE_LOCAL_QUALIFICATION: "Local trust + qualification certificate",
}


# ---------------------------------------------------------------------------
# Consequential-action classification (fail-closed: err toward "consequential")
# ---------------------------------------------------------------------------


def is_consequential(
    step: Step,
    workflow: Optional[Workflow] = None,
    *,
    require_current_risk_certification: bool = True,
    certifying_policy: Optional[Policy] = None,
    certifying_policy_sha256: Optional[str] = None,
) -> bool:
    """Whether ``step`` commits a consequential (irreversible) write.

    Fail-closed union of every signal the codebase already carries: the
    compiled ``risk`` label, the write-shaped heuristic
    (:func:`openadapt_flow.risk.classify_step_risk`), and the presence of a
    declared system-of-record effect. A step any of these flag is treated as a
    write for coverage purposes.

    Production profiles require a current passing qualification certification
    before an operator down-classification is authoritative. Legacy/no-profile
    qualification gates instead bind the typed project decision through their
    live policy decision and exact sealed manifest.
    """
    return project_step_safety(
        step,
        workflow,
        require_current_certification=require_current_risk_certification,
        certifying_policy=certifying_policy,
        certifying_policy_sha256=certifying_policy_sha256,
    ).consequential


def must_be_identity_armed(
    step: Step,
    workflow: Optional[Workflow] = None,
    *,
    require_current_risk_certification: bool = True,
    certifying_policy: Optional[Policy] = None,
    certifying_policy_sha256: Optional[str] = None,
) -> bool:
    """Whether the pre-click identity check MUST be armed on ``step``.

    Every consequential action requires identity. An action without a target
    identity contract is an identity-coverage defect, not an exemption. An
    identity-applicable entity-navigation action also requires identity.
    """
    consequential = is_consequential(
        step,
        workflow,
        require_current_risk_certification=require_current_risk_certification,
        certifying_policy=certifying_policy,
        certifying_policy_sha256=certifying_policy_sha256,
    )
    if consequential:
        return True
    if not is_identity_applicable(step):
        return False
    return "entity_navigation" in step_tags(
        step,
        workflow,
        require_current_certification=require_current_risk_certification,
        certifying_policy=certifying_policy,
        certifying_policy_sha256=certifying_policy_sha256,
    )


# ---------------------------------------------------------------------------
# Report model
# ---------------------------------------------------------------------------


class GateResult(BaseModel):
    """The outcome of one admission gate."""

    gate: str
    title: str
    passed: bool
    #: A WARNING-only result: informational, does NOT fail the run (used for the
    #: unsealed-template notice when ``strict_templates`` is off).
    warning: bool = False
    detail: str = ""
    #: Step ids that caused a refusal (empty on a pass).
    offenders: list[str] = Field(default_factory=list)

    def render(self) -> str:
        if self.passed and self.warning:
            mark = "WARN"
        elif self.passed:
            mark = "PASS"
        else:
            mark = "REFUSE"
        line = f"  [{mark}] {self.title}: {self.detail}"
        if self.offenders:
            shown = ", ".join(self.offenders[:8])
            if len(self.offenders) > 8:
                shown += f", ... (+{len(self.offenders) - 8} more)"
            line += f"\n         steps: {shown}"
        return line


class RunGateReport(BaseModel):
    """The whole admission decision: a coverage report and a pass/refuse verdict.

    ``passed`` is True only when EVERY non-warning gate passed. A refused report
    lists which gate(s) refused and why, so the operator sees the FIRST thing to
    fix, not a generic denial.
    """

    workflow_name: str
    policy_name: str
    policy_contract_sha256: Optional[str] = Field(
        default=None, pattern="^[a-f0-9]{64}$"
    )
    execution_profile: Optional[Literal["demo", "standard", "regulated"]] = None
    gates: list[GateResult] = Field(default_factory=list)
    bundle_content_digest: Optional[str] = Field(default=None, pattern="^[a-f0-9]{64}$")
    required_identity_step_ids: list[str] = Field(default_factory=list)
    effect_verifier_configured: bool = False
    minimum_effect_tier: Optional[int] = Field(default=None, ge=1, le=4)
    qualified_effect_requirements: list[QualifiedEffectRequirement] = Field(
        default_factory=list
    )
    api_actuator_configured: bool = False
    unverified_write_approval_granted: bool = False
    admitted_interstitials_digest: Optional[str] = Field(
        default=None, pattern="^[a-f0-9]{64}$"
    )

    @property
    def passed(self) -> bool:
        return all(g.passed for g in self.gates if not g.warning)

    @property
    def refusals(self) -> list[GateResult]:
        return [g for g in self.gates if not g.passed]

    def gate(self, gate_id: str) -> Optional[GateResult]:
        """The result for ``gate_id`` (or None if the gate was not evaluated)."""
        for g in self.gates:
            if g.gate == gate_id:
                return g
        return None

    def render(self) -> str:
        head = (
            f"{'ADMIT' if self.passed else 'REFUSE'}: "
            f"workflow {self.workflow_name!r}"
            + (
                f" under {self.execution_profile!r} profile"
                if self.execution_profile
                else ""
            )
            + f" vs policy {self.policy_name!r}"
        )
        lines = [head]
        lines.extend(g.render() for g in self.gates)
        if not self.passed:
            names = ", ".join(g.title for g in self.refusals if not g.warning)
            lines.append(
                f"  -> RUN REFUSED (fail-closed): {names}. Nothing was executed."
            )
        else:
            lines.append("  -> ADMITTED: all fail-closed gates satisfied.")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def evaluate_run_gate(
    workflow: Workflow,
    *,
    bundle_dir: Path | str,
    deployment: DeploymentConfig,
    effect_verifier: object | None,
    api_actuator: object | None = None,
    interstitials: Optional[list[Interstitial]] = None,
    policy_source: Optional[str] = None,
    approval_available: bool = False,
    strict_templates: bool = False,
    require_encryption: bool = True,
    pinned_content_digest: Optional[str] = None,
    pinned_compiler_version: Optional[str] = None,
    pinned_lineage: Optional[Callable[[str, str], Optional[str]]] = None,
    profile_contract: Optional[ExecutionProfileContract] = None,
    effective_durable: Optional[bool] = None,
    effective_require_settled: Optional[bool] = None,
    qualification_evidence_only: bool = False,
    subroutine_library: Optional[SubroutineLibrary] = None,
    subroutine_workflow_id: Optional[str] = None,
    trust_dir: Optional[Path | str] = None,
    local_qualification_cert: Optional[Path | str | Mapping[str, Any]] = None,
    require_local_qualification: bool = False,
    now: Optional[datetime] = None,
) -> RunGateReport:
    """Admit or refuse ``workflow`` for a regulated run in this deployment.

    Pure: reads the bundle + deployment wiring and returns a
    :class:`RunGateReport`. It executes nothing and writes nothing.

    Args:
        workflow: The loaded bundle (already decrypted, if it was encrypted --
            :meth:`Workflow.load` sets ``workflow.encrypted`` accordingly).
        bundle_dir: The bundle directory on disk (for manifest / template
            checks).
        deployment: The deployment wiring (policy, effects substrate, ...).
        effect_verifier: The verifier constructed for this deployment (None when
            ``effects.kind`` is ``none`` -- i.e. no independent write verifier).
        interstitials: Additional runtime interstitial declarations. The gate
            evaluates and records their exact digest before authorization; a
            caller cannot add a pre-step key/click action after admission.
        policy_source: Certifying policy name / path. Defaults to the
            deployment's ``policy.policy``, then to
            :func:`default_certifying_policy`.
        approval_available: The operator has EXPLICITLY approved executing writes
            whose effects cannot be independently verified in this deployment
            (gate 4 fallback). Default False (fail closed).
        strict_templates: Treat any genuinely unsealed template / screenshot
            asset as a REFUSAL rather than a warning (gate 6). Ciphertexts
            produced by ``Workflow.save(encrypt=True)`` satisfy this gate.
        require_encryption: Require the bundle be AES-GCM encrypted at rest
            (gate 6). Default True (fail closed).
        pinned_content_digest / pinned_compiler_version: Optional version pins
            (gate 7); a supplied pin that does not match the sealed manifest
            refuses the run.
        pinned_lineage: ``(pinned, actual) -> refusal`` for a bundle that
            is not the pinned one. A repaired version of the pinned bundle,
            re-qualified and re-admitted with signed lineage
            (:func:`openadapt_flow.repair.readmission.lineage_check`), passes
            the pin; any other bundle, or a lineage that doesn't verify, is
            refused.
        subroutine_library / subroutine_workflow_id: The current subroutine
            library and the id the workflow was registered under when it was
            certified (default: the workflow name). Gate 8 re-admits every
            embedded subroutine against this library on every run, under
            every profile. A bundle that embeds one is refused without it.
    """
    bundle = Path(bundle_dir)
    policy_name = (
        policy_source
        or deployment.policy.policy
        or default_certifying_policy(deployment, profile_contract, api_actuator)
    )
    steps = list(iter_workflow_steps(workflow))
    minimum_effect_tier = (
        required_effect_tier(workflow, profile_contract.profile)
        if profile_contract is not None
        else None
    )
    qualified_requirements: tuple[QualifiedEffectRequirement, ...] = ()
    qualified_requirements_error: str | None = None
    if profile_contract is not None:
        try:
            qualified_requirements = qualified_effect_requirements(
                workflow, profile_contract.profile
            )
        except ValueError as exc:
            qualified_requirements_error = str(exc)
    # Production admission requires the completed qualification campaign.
    # Demo and legacy qualification harnesses may bind a typed operator review
    # through this policy decision plus the exact sealed manifest.
    require_current_risk_cert = bool(
        profile_contract is not None
        and profile_contract.production
        and not qualification_evidence_only
    )
    try:
        from openadapt_flow.policy import load_policy

        certifying_policy = load_policy(policy_name)
    except (FileNotFoundError, ValueError):
        certifying_policy = None
    certifying_policy_digest = (
        policy_contract_sha256(certifying_policy)
        if certifying_policy is not None
        else None
    )

    approval_gate = _gate_approval(
        workflow,
        steps,
        effect_verifier,
        api_actuator,
        approval_available,
        minimum_effect_tier=minimum_effect_tier,
        qualified_effect_requirements=qualified_requirements,
        qualified_effect_requirements_error=qualified_requirements_error,
        require_approval=(
            profile_contract.require_approval_for_unverified_effects
            if profile_contract is not None
            else True
        ),
        allow_approval=(
            profile_contract.allow_unverified_write_approval
            if profile_contract is not None
            else True
        ),
        require_current_risk_certification=require_current_risk_cert,
        certifying_policy=certifying_policy,
    )
    interstitial_gate = _gate_interstitials(workflow, interstitials)
    gates = []
    if profile_contract is not None:
        gates.append(
            _gate_profile(
                profile_contract,
                effective_durable,
                effective_require_settled,
            )
        )
    gates.extend(
        [
            (
                _gate_certification(
                    workflow,
                    policy_name,
                    require_current_risk_certification=require_current_risk_cert,
                    certifying_policy=certifying_policy,
                )
                if profile_contract is None or profile_contract.require_certification
                else _not_required(
                    GATE_CERTIFICATION, "not required by the Demo profile"
                )
            ),
            (
                _gate_identity(
                    workflow,
                    steps,
                    require_current_risk_certification=require_current_risk_cert,
                    certifying_policy=certifying_policy,
                )
                if profile_contract is None
                or profile_contract.require_identity_coverage
                else _not_required(GATE_IDENTITY, "not required by the Demo profile")
            ),
            (
                _gate_effect(
                    workflow,
                    steps,
                    require_postconditions=(
                        profile_contract.require_consequential_postconditions
                        if profile_contract is not None
                        else False
                    ),
                    require_current_risk_certification=require_current_risk_cert,
                    certifying_policy=certifying_policy,
                )
                if profile_contract is None or profile_contract.require_effect_contracts
                else _not_required(
                    GATE_EFFECT,
                    "not required by the Demo profile; screen evidence cannot "
                    "produce a production VERIFIED outcome",
                )
            ),
            approval_gate,
            interstitial_gate,
            _gate_encryption(
                workflow,
                bundle,
                (
                    profile_contract.require_encryption
                    if profile_contract is not None
                    else require_encryption
                ),
                (
                    profile_contract.strict_templates or strict_templates
                    if profile_contract is not None
                    else strict_templates
                ),
            ),
            _gate_manifest(
                workflow,
                bundle,
                pinned_content_digest,
                pinned_compiler_version,
                pinned_lineage,
            ),
            _gate_subroutines(
                workflow,
                subroutine_library,
                workflow_id=subroutine_workflow_id,
                qualification_evidence=qualification_evidence_only,
            ),
            _gate_local_qualification(
                workflow,
                bundle,
                trust_dir=trust_dir,
                local_qualification_cert=local_qualification_cert,
                require_local_qualification=require_local_qualification,
                profile_contract=profile_contract,
                now=now,
            ),
        ]
    )
    required_identity = (
        [
            step.id
            for step in steps
            if must_be_identity_armed(
                step,
                workflow,
                require_current_risk_certification=require_current_risk_cert,
                certifying_policy=certifying_policy,
            )
        ]
        if profile_contract is None or profile_contract.require_identity_coverage
        else []
    )
    return RunGateReport(
        workflow_name=workflow.name,
        policy_name=policy_name,
        policy_contract_sha256=certifying_policy_digest,
        execution_profile=(
            profile_contract.profile.value if profile_contract is not None else None
        ),
        gates=gates,
        bundle_content_digest=(
            workflow.manifest.content_digest if workflow.manifest is not None else None
        ),
        required_identity_step_ids=required_identity,
        effect_verifier_configured=effect_verifier is not None,
        minimum_effect_tier=(
            int(minimum_effect_tier) if minimum_effect_tier is not None else None
        ),
        qualified_effect_requirements=list(qualified_requirements),
        api_actuator_configured=api_actuator is not None,
        unverified_write_approval_granted=(
            effect_verifier is None
            and approval_available
            and (
                profile_contract is None
                or profile_contract.allow_unverified_write_approval
            )
            and approval_gate.passed
            and any(
                is_consequential(
                    step,
                    workflow,
                    require_current_risk_certification=require_current_risk_cert,
                    certifying_policy=certifying_policy,
                )
                and has_system_effect(step)
                for step in steps
            )
        ),
        admitted_interstitials_digest=(
            interstitial_declarations_digest(workflow, interstitials)
            if interstitial_gate.passed
            else None
        ),
    )


def _result(
    gate: str,
    passed: bool,
    detail: str,
    offenders: Optional[list[str]] = None,
    *,
    warning: bool = False,
) -> GateResult:
    # One step can raise several violations; list each offender once, in the
    # order first seen, so the refusal names every step exactly once.
    unique_offenders = list(dict.fromkeys(offenders or []))
    return GateResult(
        gate=gate,
        title=_GATE_TITLES[gate],
        passed=passed,
        warning=warning,
        detail=detail,
        offenders=unique_offenders,
    )


def _not_required(gate: str, detail: str) -> GateResult:
    return _result(gate, True, detail)


def _gate_profile(
    contract: ExecutionProfileContract,
    effective_durable: Optional[bool],
    effective_require_settled: Optional[bool],
) -> GateResult:
    """Verify the effective runtime satisfies the selected named posture."""

    if contract.require_durable and effective_durable is not True:
        return _result(
            GATE_PROFILE,
            False,
            f"{contract.profile.value} requires durable execution, but the "
            "effective runtime is not durable",
        )
    if contract.require_settled and effective_require_settled is not True:
        return _result(
            GATE_PROFILE,
            False,
            f"{contract.profile.value} requires settled-state detection, but "
            "the effective runtime does not require settled frames",
        )
    durability = "required and enabled" if contract.require_durable else "optional"
    settling = "required and enabled" if contract.require_settled else "optional"
    production = "production" if contract.production else "non-production"
    return _result(
        GATE_PROFILE,
        True,
        f"{contract.profile.value} ({production}); durability {durability}; "
        f"settled-state detection {settling}",
    )


def _gate_certification(
    workflow: Workflow,
    policy_name: str,
    *,
    require_current_risk_certification: bool,
    certifying_policy: Optional[Policy],
) -> GateResult:
    """Gate 1: the bundle must PASS the required certifying policy."""
    from openadapt_flow.policy import evaluate_policy, load_policy

    try:
        policy = certifying_policy or load_policy(policy_name)
    except (FileNotFoundError, ValueError) as e:
        return _result(
            GATE_CERTIFICATION,
            False,
            f"certifying policy {policy_name!r} could not be loaded: {e}",
        )
    report = evaluate_policy(
        workflow,
        policy,
        require_current_risk_certification=require_current_risk_certification,
    )
    if report.passed:
        return _result(
            GATE_CERTIFICATION,
            True,
            f"certified under {policy_name!r} ({report.n_steps} steps, 0 violations)",
        )
    offenders = [v.step_id for v in report.violations if v.step_id]
    return _result(
        GATE_CERTIFICATION,
        False,
        f"bundle is NOT certified under {policy_name!r}: "
        f"{len(report.violations)} policy violation(s) "
        f"(e.g. {report.violations[0].rule}: {report.violations[0].reason})",
        offenders,
    )


def _gate_identity(
    workflow: Workflow,
    steps: list[Step],
    *,
    require_current_risk_certification: bool,
    certifying_policy: Optional[Policy],
) -> GateResult:
    """Gate 2: every entity-sensitive / consequential action is identity-armed."""
    from openadapt_flow.runtime.target_param import UNQUALIFIED_SELECTION_REASON

    selecting = [step.id for step in steps if step.target_param is not None]
    if selecting:
        # Whatever the certifying policy: not admitted until qualification
        # covers a record-selecting click.
        return _result(
            GATE_IDENTITY,
            False,
            f"{len(selecting)} step(s) {UNQUALIFIED_SELECTION_REASON}",
            selecting,
        )
    must_arm = [
        step
        for step in steps
        if must_be_identity_armed(
            step,
            workflow,
            require_current_risk_certification=require_current_risk_certification,
            certifying_policy=certifying_policy,
        )
    ]
    unarmed = []
    for step in must_arm:
        paths = executable_actuation_paths(step)
        if ("gui" in paths and not is_identity_armed(step)) or (
            "api" in paths
            and (step.api_binding is None or not step.api_binding.identity)
        ):
            unarmed.append(step)
    total = len(must_arm)
    if not unarmed:
        return _result(
            GATE_IDENTITY,
            True,
            f"{total}/{total} entity-sensitive/consequential action(s) identity-armed",
        )
    api_steps = [
        s.id
        for s in unarmed
        if s.api_binding is not None
        and s.api_binding.kind == "web_form"
        and not s.api_binding.identity
    ]
    hint = (
        f"; the API step on {', '.join(api_steps)} names no right-record "
        "parameter (admit it with openadapt-flow api admit --identity KEY=PARAM)"
        if api_steps
        else ""
    )
    return _result(
        GATE_IDENTITY,
        False,
        f"{len(unarmed)}/{total} entity-sensitive/consequential action(s) are "
        f"UNARMED -- would act with no verified target identity{hint}",
        [s.id for s in unarmed],
    )


def _gate_effect(
    workflow: Workflow,
    steps: list[Step],
    *,
    require_postconditions: bool,
    require_current_risk_certification: bool,
    certifying_policy: Optional[Policy],
) -> GateResult:
    """Gate 3: every consequential write declares outcome contracts.

    A write with no declared system-of-record effect would be verified by the
    SCREEN only; a write whose effect binding was not derivable from the demo
    (``needs_operator_confirmation``) carries a fabricated/unconfirmed contract.
    Production profiles also require an immediate postcondition contract. These
    are bundle-level defects and cannot be waived by deployment approval.
    """
    writes = [
        step
        for step in steps
        if is_consequential(
            step,
            workflow,
            require_current_risk_certification=require_current_risk_certification,
            certifying_policy=certifying_policy,
        )
    ]
    # Each executable path needs its own exact effect contract. API-only
    # bindings omit GUI from the canonical path projection.
    screen_only = [s for s in writes if not all_effect_paths_covered(s)]
    unconfirmed = [s for s in writes if has_unconfirmed_effect_binding(s)]
    missing_postconditions = (
        [
            s
            for s in writes
            if path_requires_gui_contracts(s) and not has_postcondition_contract(s)
        ]
        if require_postconditions
        else []
    )
    offenders = sorted(
        {s.id for s in screen_only}
        | {s.id for s in unconfirmed}
        | {s.id for s in missing_postconditions}
    )
    total = len(writes)
    if not offenders:
        return _result(
            GATE_EFFECT,
            True,
            f"{total}/{total} consequential write(s) declare the required "
            "postcondition and confirmed system-of-record effect contracts",
        )
    parts = []
    if screen_only:
        path_count = sum(len(missing_effect_paths(step)) for step in screen_only)
        missing_names = sorted(
            {
                path.upper()
                for step in screen_only
                for path in missing_effect_paths(step)
            }
        )
        parts.append(
            f"{path_count} executable path(s) across {len(screen_only)} step(s) "
            f"({', '.join(missing_names)}) would be verified by SCREEN only"
        )
    if unconfirmed:
        parts.append(
            f"{len(unconfirmed)} carry an UNCONFIRMED effect binding "
            "(not derivable from the demonstration)"
        )
    if missing_postconditions:
        parts.append(
            f"{len(missing_postconditions)} have no immediate postcondition contract"
        )
    return _result(
        GATE_EFFECT,
        False,
        f"{len(offenders)}/{total} consequential write(s) lack an adequate "
        "effect contract: " + "; ".join(parts),
        offenders,
    )


def _gate_approval(
    workflow: Workflow,
    steps: list[Step],
    effect_verifier: object | None,
    api_actuator: object | None,
    approval_available: bool,
    *,
    minimum_effect_tier: Optional[VerificationTier] = None,
    qualified_effect_requirements: tuple[QualifiedEffectRequirement, ...] = (),
    qualified_effect_requirements_error: str | None = None,
    require_approval: bool = True,
    allow_approval: bool = True,
    require_current_risk_certification: bool,
    certifying_policy: Optional[Policy],
) -> GateResult:
    """Gate 4: writes with no configured verifier need explicit approval.

    A consequential write that DECLARES an effect but has NO verifier wired for
    this deployment cannot be verified (its effect would go
    unchecked). It is admitted ONLY under explicit operator approval; otherwise
    the run halts. Writes that DO have a verifier need nothing here.
    """
    if qualified_effect_requirements_error is not None:
        return _result(
            GATE_APPROVAL,
            False,
            "qualified effect requirements are invalid: "
            f"{qualified_effect_requirements_error}",
        )
    requirement_by_ref = {
        (item.step_id, item.actuation_path, item.effect_index): item
        for item in qualified_effect_requirements
    }
    writes = [
        step
        for step in steps
        if is_consequential(
            step,
            workflow,
            require_current_risk_certification=require_current_risk_certification,
            certifying_policy=certifying_policy,
        )
        and has_system_effect(step)
    ]
    if effect_verifier is not None:
        weak: list[str] = []
        untyped: list[str] = []
        observed: list[VerificationTier] = []
        required_observed: list[VerificationTier] = []
        for step in writes:
            for path, effects in iter_effect_paths(step):
                for index, effect in enumerate(effects):
                    tier = verifier_effect_tier(effect_verifier, effect)
                    requirement = requirement_by_ref.get((step.id, path, index))
                    required_tier = (
                        VerificationTier(requirement.minimum_tier)
                        if requirement is not None
                        else minimum_effect_tier
                    )
                    if tier is None:
                        untyped.append(step.id)
                    elif required_tier is not None and not tier.satisfies(
                        required_tier
                    ):
                        weak.append(step.id)
                        observed.append(tier)
                        required_observed.append(required_tier)
        if untyped and (minimum_effect_tier is not None or requirement_by_ref):
            return _result(
                GATE_APPROVAL,
                False,
                f"{len(set(untyped))} consequential write(s) use a verifier "
                "that does not declare a machine-readable evidence tier",
                sorted(set(untyped)),
            )
        if weak:
            tiers = ", ".join(
                sorted({tier.name.lower().replace("_", "-") for tier in observed})
            )
            required_names = ", ".join(
                sorted(
                    {tier.name.lower().replace("_", "-") for tier in required_observed}
                )
            )
            return _result(
                GATE_APPROVAL,
                False,
                f"{len(set(weak))} consequential write(s) have {tiers} evidence; "
                f"their qualified effects require {required_names}",
                sorted(set(weak)),
            )
        return _result(
            GATE_APPROVAL,
            True,
            f"a verifier satisfying the required evidence tier is configured; "
            f"{len(writes)} declared write(s) are covered",
        )
    # No verifier: every declared write is unverifiable in this deployment.
    if not writes:
        # Nothing here to approve. A consequential write that declares no
        # effect at all is refused by the effect-coverage gate, so don't
        # claim that no write needs verification.
        undeclared = [
            step
            for step in steps
            if is_consequential(
                step,
                workflow,
                require_current_risk_certification=require_current_risk_certification,
                certifying_policy=certifying_policy,
            )
        ]
        if undeclared:
            return _result(
                GATE_APPROVAL,
                True,
                f"nothing to approve: none of the {len(undeclared)} consequential "
                "write(s) declares a system-of-record effect (see Effect coverage)",
            )
        return _result(
            GATE_APPROVAL,
            True,
            "no consequential writes require effect verification",
        )
    direct_api_writes = [
        step
        for step in writes
        if api_actuator is not None and step.api_binding is not None
    ]
    if direct_api_writes:
        return _result(
            GATE_APPROVAL,
            False,
            f"{len(direct_api_writes)} direct API write(s) have no verifier; "
            "operator approval cannot replace the API tier's independent outcome "
            "check",
            [step.id for step in direct_api_writes],
        )
    if minimum_effect_tier is not None:
        return _result(
            GATE_APPROVAL,
            False,
            f"{len(writes)} consequential write(s) lack a verifier at the "
            "evidence tier required by this execution profile; an approval "
            "cannot convert unverified completion into VERIFIED",
            [step.id for step in writes],
        )
    if approval_available and not allow_approval:
        return _result(
            GATE_APPROVAL,
            False,
            "this execution profile does not permit unverified-write approval",
            [step.id for step in writes],
        )
    if approval_available and allow_approval:
        vacuous = [step for step in writes if not has_screen_postcondition(step)]
        if vacuous:
            return _result(
                GATE_APPROVAL,
                False,
                f"{len(vacuous)} approved-unverified GUI write(s) have no "
                "screen postcondition floor",
                [step.id for step in vacuous],
            )
        return _result(
            GATE_APPROVAL,
            True,
            f"NO verifier configured, but {len(writes)} unverifiable write(s) "
            "were EXPLICITLY approved by the operator (approval fallback)",
            [s.id for s in writes],
        )
    if not require_approval:
        return _result(
            GATE_APPROVAL,
            True,
            f"{len(writes)} consequential write(s) have no verifier; Demo may "
            "execute, but the result cannot be production VERIFIED",
            [s.id for s in writes],
        )
    return _result(
        GATE_APPROVAL,
        False,
        f"{len(writes)} consequential write(s) cannot be independently verified "
        "(no verifier configured for this deployment) and no explicit approval "
        "was provided -- halting",
        [s.id for s in writes],
    )


def _gate_interstitials(
    workflow: Workflow,
    runtime_interstitials: Optional[list[Interstitial]],
) -> GateResult:
    """Admit the exact declarative pre-step action surface.

    Schema validation enforces affirmative visual detection, Escape-only or a
    structurally/template-anchored click, explicit reversible/non-consequential
    risk, and visual clearance. Any explicitly referenced asset must already be
    present in the workflow's sealed manifest; runtime declarations may reuse a
    sealed bundle asset but cannot smuggle in an unreviewed file after the gate.
    """

    declarations = [*workflow.interstitials, *(runtime_interstitials or [])]
    validated: list[Interstitial] = []
    for declaration in declarations:
        try:
            validated.append(
                Interstitial.model_validate(declaration.model_dump(mode="python"))
            )
        except Exception as exc:
            return _result(
                GATE_INTERSTITIALS,
                False,
                "interstitial declaration is invalid and cannot be admitted "
                f"({type(exc).__name__})",
                [getattr(declaration, "name", "<invalid>")],
            )

    if not validated:
        return _result(
            GATE_INTERSTITIALS,
            True,
            "no automatic interstitial actions declared",
        )

    from openadapt_flow.bundle_validation import interstitial_asset_paths

    sealed_assets = (
        set(workflow.manifest.file_hashes) if workflow.manifest is not None else set()
    )
    missing = sorted(interstitial_asset_paths(validated) - sealed_assets)
    if missing:
        return _result(
            GATE_INTERSTITIALS,
            False,
            f"{len(missing)} interstitial asset(s) are not sealed in the bundle "
            "manifest",
            missing,
        )

    digest = interstitial_declarations_digest(workflow, runtime_interstitials)
    automatic = sum(
        declaration.dismiss_key is not None or declaration.dismiss_anchor is not None
        for declaration in validated
    )
    blocking = len(validated) - automatic
    return _result(
        GATE_INTERSTITIALS,
        True,
        f"admitted {automatic} automatic and {blocking} blocking declaration(s) "
        f"under digest {digest[:16]}...",
    )


def build_runtime_authorization(
    workflow: Workflow,
    report: RunGateReport,
    *,
    approval_source: str = "local-cli-explicit-flag",
    params: Optional[dict[str, str]] = None,
    worklists: Optional[dict[str, list[dict[str, str]]]] = None,
    interstitials: Optional[list[Interstitial]] = None,
) -> GovernedRunAuthorization:
    """Bind a successful admission decision to the exact sealed workflow.

    The returned capability is passed in-memory to :class:`Replayer`.  It
    enforces two facts that admission alone cannot: identity-required steps
    must receive an affirmative live verdict, and an approved unverifiable GUI
    write must be the exact step/effect contract the operator admitted.
    """
    if not report.passed:
        raise ValueError("cannot authorize a workflow that failed the run gate")
    if workflow.manifest is None or not workflow.manifest.content_digest:
        raise ValueError("cannot authorize an unsealed workflow")
    if report.bundle_content_digest != workflow.manifest.content_digest:
        raise ValueError("run gate report belongs to a different workflow")
    if report.policy_contract_sha256 is None:
        raise ValueError("run gate report has no exact admitted policy digest")

    from openadapt_flow.bundle_validation import (
        BundleIntegrityError,
        content_identity_digest,
    )

    try:
        recomputed = content_identity_digest(workflow, workflow.manifest.file_hashes)
    except BundleIntegrityError as exc:
        raise ValueError("workflow changed after the run gate evaluated it") from exc
    if recomputed != report.bundle_content_digest:
        raise ValueError("workflow changed after the run gate evaluated it")

    declarations_digest = interstitial_declarations_digest(workflow, interstitials)
    if report.admitted_interstitials_digest is None:
        if workflow.interstitials or interstitials:
            raise ValueError(
                "run gate report did not admit the interstitial declarations"
            )
    elif report.admitted_interstitials_digest != declarations_digest:
        raise ValueError(
            "interstitial declarations changed after the run gate evaluated them"
        )

    steps = list(iter_workflow_steps(workflow))
    require_current_risk_cert = report.execution_profile in {
        "standard",
        "regulated",
    }
    approvals: list[UnverifiedWriteApproval] = []
    if report.unverified_write_approval_granted:
        approvals = [
            UnverifiedWriteApproval(
                step_id=step.id,
                effect_contract_hashes=tuple(
                    effect.contract_hash() for effect in step.effects
                ),
            )
            for step in steps
            if is_consequential(
                step,
                workflow,
                require_current_risk_certification=require_current_risk_cert,
                certifying_policy_sha256=report.policy_contract_sha256,
            )
            # This capability authorizes only an unverifiable GUI write.  API
            # effects belong to the independently verified API actuation path
            # and must never create (or be conflated with) a GUI approval.
            and bool(step.effects)
        ]

    return GovernedRunAuthorization(
        bundle_content_digest=workflow.manifest.content_digest,
        runtime_inputs_digest=runtime_inputs_digest(
            workflow,
            params,
            worklists,
            interstitials=interstitials,
        ),
        admitted_policy_name=report.policy_name,
        admitted_policy_contract_sha256=report.policy_contract_sha256,
        execution_profile=report.execution_profile,
        minimum_effect_tier=report.minimum_effect_tier,
        qualified_effect_requirements=tuple(report.qualified_effect_requirements),
        required_identity_step_ids=tuple(report.required_identity_step_ids),
        unverified_write_approvals=tuple(approvals),
        approval_source=approval_source,
        api_steps=admitted_api_steps(workflow),
    )


def build_qualification_case_authorization(
    workflow: Workflow,
    report: RunGateReport,
    *,
    case_id: str,
    params: Optional[dict[str, str]],
    worklists: Optional[dict[str, list[dict[str, str]]]],
    campaign_id: str,
    run_id: str,
    campaign_permit_binding: Optional[dict[str, object]] = None,
    fault_driver: Any = None,
) -> GovernedRunAuthorization:
    """Build the exact authority for one governed qualification-case run.

    Qualification exporters and the CLI share this trust boundary.  Callers
    supply a Standard-profile admission report produced with
    ``qualification_evidence_only=True``; this function binds the current
    project revision, case, inputs, action paths, campaign, run, and optional
    signed fault driver into one immutable runtime capability.
    """

    from openadapt_flow.qualification import (
        QualificationCaseKind,
        qualification_action_requirements,
        qualification_campaign_id_sha256,
        qualification_run_id_sha256,
    )
    from openadapt_flow.qualification_faults import sha256_bytes

    if report.execution_profile != "standard":
        raise ValueError("qualification cases require the Standard profile")
    project = workflow.qualification
    if project is None:
        raise ValueError("qualification case requires a qualification project")
    case = next((item for item in project.cases if item.id == case_id), None)
    if case is None:
        raise ValueError("qualification case is not declared by this project")
    if not case.action_targets or case.runtime_input_sha256 is None:
        raise ValueError("qualification case has no exact approved action/input scope")
    input_sha256 = runtime_inputs_digest(workflow, params, worklists)
    if input_sha256 != case.runtime_input_sha256:
        raise ValueError("qualification case inputs do not match the approved case")

    authorization = build_runtime_authorization(
        workflow,
        report,
        approval_source="qualification-campaign",
        params=params,
        worklists=worklists,
    )
    _required_actions, required_identity = qualification_action_requirements(workflow)
    updates: dict[str, Any] = {
        "authorization_id": run_id,
        "qualification_project_id": project.project_id,
        "qualification_project_revision": project.revision,
        "qualification_project_contract_sha256": project.contract_sha256(),
        "qualification_case_id": case.id,
        "qualification_campaign_id_sha256": qualification_campaign_id_sha256(
            campaign_id
        ),
        "qualification_case_input_sha256": input_sha256,
        "qualification_run_id_sha256": qualification_run_id_sha256(run_id),
        "qualification_case_kind": case.kind.value,
        "qualification_case_action_paths": {
            target.step_id: target.actuation_path for target in case.action_targets
        },
        "required_identity_step_ids": tuple(sorted(required_identity)),
    }
    if case.kind is not QualificationCaseKind.REPRESENTATIVE:
        target = case.resolved_fault_target()
        if target is None:
            raise ValueError("qualification fault case has no exact target")
        if fault_driver is None:
            raise ValueError("qualification fault case requires a fault driver")
        try:
            updates.update(
                {
                    "qualification_fault_driver_id": fault_driver.driver_id,
                    "qualification_fault_driver_contract_sha256": (
                        fault_driver.contract_sha256
                    ),
                    "qualification_fault_driver_key_id": (
                        fault_driver.attestation_key_id
                    ),
                    "qualification_fault_step_id_sha256": sha256_bytes(
                        target.step_id.encode("utf-8")
                    ),
                }
            )
        except Exception as exc:
            raise ValueError(
                "qualification fault driver identity is unavailable"
            ) from exc
    elif fault_driver is not None:
        raise ValueError("representative qualification case cannot bind a fault driver")

    if campaign_permit_binding is not None:
        permit_fields = {
            field
            for field in GovernedRunAuthorization.model_fields
            if field.startswith("qualification_campaign_")
        }
        if set(campaign_permit_binding) != permit_fields:
            raise ValueError("qualification campaign permit binding is incomplete")
        updates.update(campaign_permit_binding)

    bound = authorization.model_copy(update=updates)
    validation_error = bound.validate_workflow(workflow)
    if validation_error is not None:
        raise ValueError(
            f"qualification evidence does not match this exact case: {validation_error}"
        )
    return bound


def _template_asset_encryption(
    workflow: Workflow, bundle: Path
) -> tuple[list[str], list[str], list[str]]:
    """Return logical assets, cleartext leaks, and uncovered declared assets."""

    assets: set[str] = set()
    unsealed: set[str] = set()
    uncovered: set[str] = set()
    manifest = workflow.manifest
    declared = set(manifest.file_hashes) if manifest is not None else set()
    if manifest is not None:
        assets.update(declared)
    tdir = bundle / "templates"
    if tdir.is_dir():
        for p in tdir.rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(bundle).as_posix()
            if rel.endswith(".enc"):
                logical = rel.removesuffix(".enc")
                assets.add(logical)
                if not crypto.is_encrypted(p.read_bytes()):
                    unsealed.add(rel)
            else:
                assets.add(rel)
                unsealed.add(rel)
    if workflow.encrypted:
        authenticated = workflow.decrypted_templates()
        for rel in declared:
            ciphertext = bundle / f"{rel}.enc"
            if (
                not ciphertext.is_file()
                or not crypto.is_encrypted(ciphertext.read_bytes())
                or rel not in authenticated
            ):
                uncovered.add(rel)
    return sorted(assets), sorted(unsealed), sorted(uncovered)


def _gate_subroutines(
    workflow: Workflow,
    library: Optional[SubroutineLibrary],
    *,
    workflow_id: Optional[str],
    qualification_evidence: bool,
) -> GateResult:
    """Gate 8: every embedded subroutine is admitted by the CURRENT library.

    Applies under every profile, Demo included: a superseded or edited
    subroutine body is not the one anyone qualified. Refusals carry the same
    stable codes as certification (``superseded``, ``not_qualified``, ...)
    and name subroutines and codes only, never screen text or values.
    """

    if not uses_subroutines(workflow):
        return _result(GATE_SUBROUTINES, True, "bundle embeds no subroutine")
    admission = admit_for_run(
        workflow,
        library,
        workflow_id=workflow_id,
        qualification_evidence=qualification_evidence,
    )
    if admission.admitted:
        names = sorted({use.name for use in admission.uses})
        return _result(
            GATE_SUBROUTINES,
            True,
            f"{len(admission.uses)} embedded subroutine use(s) admitted by the "
            f"current library ({', '.join(names)})",
        )
    shown = "; ".join(
        f"{refusal.code}: {refusal.message}" for refusal in admission.refusals[:4]
    )
    if len(admission.refusals) > 4:
        shown += f"; ... (+{len(admission.refusals) - 4} more)"
    return _result(
        GATE_SUBROUTINES,
        False,
        f"{len(admission.refusals)} embedded subroutine refusal(s) against the "
        f"current library ({shown})",
        [refusal.subflow for refusal in admission.refusals],
    )


def _gate_encryption(
    workflow: Workflow,
    bundle: Path,
    require_encryption: bool,
    strict_templates: bool,
) -> GateResult:
    """Gate 6: the bundle is AES-GCM encrypted at rest (+ template coverage)."""
    if require_encryption and not workflow.encrypted:
        return _result(
            GATE_ENCRYPTION,
            False,
            "bundle workflow.json is NOT encrypted at rest (AES-256-GCM). "
            "Set OPENADAPT_BUNDLE_KEY, seal a new candidate with "
            "`openadapt-flow seal SOURCE --out DEST`, then certify that exact "
            "sealed destination",
        )
    templates, unsealed, uncovered = _template_asset_encryption(workflow, bundle)
    enc_note = "encrypted" if workflow.encrypted else "plaintext (not required)"
    if not templates:
        return _result(
            GATE_ENCRYPTION,
            True,
            f"workflow.json {enc_note}; no template/screenshot assets present",
        )
    if workflow.encrypted and uncovered:
        return _result(
            GATE_ENCRYPTION,
            False,
            f"workflow.json encrypted, but {len(uncovered)} declared template/"
            "screenshot asset(s) lack authenticated ciphertext coverage",
            uncovered,
        )
    if workflow.encrypted and unsealed:
        return _result(
            GATE_ENCRYPTION,
            False,
            f"workflow.json encrypted, but {len(unsealed)} plaintext template/"
            "screenshot asset(s) remain on disk; mixed encrypted/plaintext "
            "bundles are refused",
            unsealed,
        )
    if not unsealed:
        return _result(
            GATE_ENCRYPTION,
            True,
            f"workflow.json {enc_note}; {len(templates)} template/screenshot "
            "asset(s) encrypted at rest",
        )
    if strict_templates:
        return _result(
            GATE_ENCRYPTION,
            False,
            f"workflow.json {enc_note}, but {len(unsealed)} template/screenshot "
            "asset(s) are UNSEALED (plaintext at rest) and --strict-templates "
            "is set",
            unsealed,
        )
    return _result(
        GATE_ENCRYPTION,
        True,
        f"workflow.json {enc_note}; WARNING: {len(unsealed)} template/"
        "screenshot asset(s) are unsealed (plaintext at rest) -- protect via "
        "disk encryption or run with --strict-templates to refuse",
        unsealed,
        warning=True,
    )


def _gate_manifest(
    workflow: Workflow,
    bundle: Path,
    pinned_content_digest: Optional[str],
    pinned_compiler_version: Optional[str],
    pinned_lineage: Optional[Callable[[str, str], Optional[str]]] = None,
) -> GateResult:
    """Gate 7: sealed integrity manifest re-verifies + version pins match."""
    from openadapt_flow.bundle_validation import (
        BundleIntegrityError,
        verify_integrity,
    )

    manifest = workflow.manifest
    if manifest is None or not manifest.content_digest:
        return _result(
            GATE_MANIFEST,
            False,
            "bundle carries no integrity-sealed manifest (no content digest) "
            "-- cannot verify provenance or version-pin it",
        )
    try:
        verify_integrity(
            workflow,
            bundle,
            manifest,
            decrypted_assets=(
                workflow.decrypted_templates() if workflow.encrypted else None
            ),
        )
    except BundleIntegrityError as e:
        return _result(
            GATE_MANIFEST,
            False,
            f"manifest integrity FAILED (bundle modified after sealing): {e}",
        )
    lineage_note = ""
    if pinned_content_digest and pinned_content_digest != manifest.content_digest:
        refusal = (
            pinned_lineage(pinned_content_digest, manifest.content_digest)
            if pinned_lineage is not None
            else "no repair lineage was checked"
        )
        if refusal is not None:
            return _result(
                GATE_MANIFEST,
                False,
                "bundle content digest does not match the pinned digest "
                f"(pinned {pinned_content_digest[:16]}..., bundle "
                f"{manifest.content_digest[:16]}...; {refusal})",
            )
        lineage_note = (
            f"; a re-qualified repair of the pinned {pinned_content_digest[:16]}..., "
            "re-admitted with signed lineage"
        )
    version = manifest.provenance.compiler_version
    if pinned_compiler_version and pinned_compiler_version != version:
        return _result(
            GATE_MANIFEST,
            False,
            f"bundle compiler version {version!r} does not match the pinned "
            f"version {pinned_compiler_version!r}",
        )
    pin_note = ""
    if pinned_content_digest or pinned_compiler_version:
        pin_note = " (version pin matches)"
    return _result(
        GATE_MANIFEST,
        True,
        f"integrity-sealed manifest re-verified "
        f"(digest {manifest.content_digest[:16]}..., compiler "
        f"{version or 'unstamped'}){pin_note}{lineage_note}",
    )


def _gate_local_qualification(
    workflow: Workflow,
    bundle: Path,
    *,
    trust_dir: Optional[Path | str],
    local_qualification_cert: Optional[Path | str | Mapping[str, Any]],
    require_local_qualification: bool,
    profile_contract: Optional[ExecutionProfileContract],
    now: Optional[datetime],
) -> GateResult:
    """Gate 9: validate customer trust root and local qualification certificate.

    Enforcement is decided by configuration, never by files inside the
    mutable bundle: a trust root (``trust_dir`` or ``$OPENADAPT_TRUST_DIR``)
    or ``require_local_qualification`` makes a signed
    ``openadapt.local-qualification/v1`` certificate bound to this sealed
    bundle mandatory, so deleting ``local_qualification.json`` refuses the
    run. A certificate found without that configuration is still verified
    (and so refused without a trust root); its presence can only refuse.
    """
    effective_trust = configured_trust_dir(trust_dir)
    enforced = require_local_qualification or effective_trust is not None
    cert_source: Optional[Path | str | Mapping[str, Any]] = local_qualification_cert
    if cert_source is None:
        default_cert_path = bundle / DEFAULT_LOCAL_QUALIFICATION_FILENAME
        if default_cert_path.is_file():
            cert_source = default_cert_path

    if cert_source is None and not enforced:
        reason = (
            "not required by the Demo profile"
            if profile_contract is not None and not profile_contract.production
            else "no local trust root or local qualification requirement configured"
        )
        return _not_required(GATE_LOCAL_QUALIFICATION, reason)

    if cert_source is None:
        source = "trust root configured" if effective_trust else "required"
        return _result(
            GATE_LOCAL_QUALIFICATION,
            False,
            f"local qualification certificate missing ({source}); a signed "
            f"{DEFAULT_LOCAL_QUALIFICATION_FILENAME} bound to this sealed "
            "bundle is mandatory",
        )

    bundle_digest = (
        workflow.manifest.content_digest if workflow.manifest is not None else None
    )
    status = verify_local_qualification_certificate(
        cert_source,
        trust_dir=effective_trust,
        workflow_name=workflow.name,
        bundle_dir=bundle,
        bundle_content_digest=bundle_digest,
        now=now,
    )
    return _result(GATE_LOCAL_QUALIFICATION, status.admitted, status.detail)
