"""Policy schema, certifier, and linter — turn coverage DISCLOSURE into
pre-deploy ENFORCEMENT.

The compiler and run reports already *disclose* weak coverage (unarmed clicks,
vacuous postconditions, opt-in risk). "Compiled successfully" is not the same
as "safe to run unattended": a broad study compiled 29/29 bundles but only 17
replayed safely. This module makes ``runnable`` distinct from ``certified
safe``:

- :func:`lint_workflow` reports a bundle's coverage GAPS (unarmed clicks,
  vacuous postconditions, under-classified risk) with a severity each — advice,
  policy-independent.
- :class:`Policy` + :func:`evaluate_policy` ENFORCE a named policy: a compiled
  bundle either passes or is REFUSED before it ever runs, with a structured
  report naming every violating step and why.

This is a compile-time / pre-deploy layer. It does NOT touch the replayer's
runtime behaviour or the identity/heal logic (``docs/LIMITS.md`` still governs
what happens once a certified bundle runs).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from openadapt_flow.ir import (
    ActionKind,
    Postcondition,
    PostconditionKind,
    Step,
    Workflow,
    focus_identity_is_specific,
)
from openadapt_flow.risk import classify_step_risk, is_local_edit, step_text
from openadapt_flow.traversal import iter_workflow_steps
from openadapt_flow.verification import declared_effect_is_independent_read

if TYPE_CHECKING:
    from openadapt_flow.runtime.effects import Effect

# Action kinds that a pre-actuation identity check applies to — kept in
# lockstep with the replayer. An anchored KEY (notably Enter/Return submission)
# can commit the selected record just as surely as a click.
_IDENTITY_ACTIONS = (
    ActionKind.CLICK,
    ActionKind.DOUBLE_CLICK,
    ActionKind.RIGHT_CLICK,
    ActionKind.DRAG,
    ActionKind.TYPE,
    ActionKind.SELECT_OPTION,
    ActionKind.KEY,
    ActionKind.HOTKEY,
)
_CLICK_ACTIONS = (
    ActionKind.CLICK,
    ActionKind.DOUBLE_CLICK,
    ActionKind.RIGHT_CLICK,
)
# Kinds expected to produce an observable effect worth asserting. SCROLL is
# excluded by design (the compiler mines no postconditions for it — its effect
# is verified by the next step's resolution); WAIT asserts nothing either.
_EFFECT_ACTIONS = (
    ActionKind.CLICK,
    ActionKind.DOUBLE_CLICK,
    ActionKind.RIGHT_CLICK,
    ActionKind.DRAG,
    ActionKind.TYPE,
    ActionKind.SELECT_OPTION,
    ActionKind.KEY,
    ActionKind.HOTKEY,
)


# ---------------------------------------------------------------------------
# Per-step analysis primitives (shared by the linter and the certifier)
# ---------------------------------------------------------------------------


def is_identity_applicable(step: Step) -> bool:
    """True for anchored actions the runtime can identity-gate."""
    return step.anchor is not None and step.action in _IDENTITY_ACTIONS


def is_identity_armed(step: Step) -> bool:
    """True when the step's pre-click identity check will actually run.

    The compiler-written ``identity_armed`` field is an audit flag, not the
    identity evidence. An explicit false remains a refusal. Otherwise require
    the ground truth the replayer uses: structured/context identity, an
    identity template, an identifier crop, or a create-new form's identity.
    """
    if step.identity_armed is False:
        return False
    a = step.anchor
    return a is not None and bool(
        a.context_text
        or a.structured_identity
        or a.identity_template
        or a.identifier_crop
        or a.form_identity
    )


def has_identifier_crop(step: Step) -> bool:
    """True when the step carries a compiler-emitted pixel identifier crop
    (``anchor.identifier_crop``) — the artifact that arms the pixel-compare
    identity tier on remote-display/pixel replays (Citrix/RDP), where no
    DOM/UIA text exists to verify \"right record\" with."""
    return step.anchor is not None and bool(step.anchor.identifier_crop)


def has_structured_identity(step: Step) -> bool:
    """True when the step's identity rests on STRUCTURED (DOM/UIA/AX) text —
    plaintext (``structured_identity``) or its PHI-free salted-hash form
    (``identity_template.structured``). Such a step verifies identity on the
    structured tier wherever the replay backend exposes structured text; the
    pixel crop only matters for it on a pixel-only replay substrate."""
    a = step.anchor
    if a is None:
        return False
    if a.structured_identity:
        return True
    return a.identity_template is not None and bool(a.identity_template.structured)


def expects_effect(step: Step) -> bool:
    """True for steps that should carry an effect assertion (see
    ``_EFFECT_ACTIONS``)."""
    return step.action in _EFFECT_ACTIONS


def is_vacuous(step: Step) -> bool:
    """True when an effect-expecting step can pass with no outcome evidence.

    TYPE is not vacuous merely because ``expect`` is empty: replay has an
    intrinsic, fail-closed typed-input read-back and records
    ``StepResult.input_verified``. Parameterized values are deliberately
    excluded from static visual postconditions. Other effect-expecting actions
    still require an authored or compiler-mined postcondition.
    """
    if not path_requires_gui_contracts(step):
        return False
    if step.action in (ActionKind.TYPE, ActionKind.SELECT_OPTION):
        return False
    return expects_effect(step) and not any(_asserts(pc) for pc in step.expect)


def _asserts(pc: Postcondition) -> bool:
    """Whether a postcondition can fail: a FOCUS_ON must name one element."""

    if pc.kind is PostconditionKind.FOCUS_ON:
        return focus_identity_is_specific(pc)
    return True


def has_screen_postcondition(step: Step) -> bool:
    """True when the step carries at least one SCREEN postcondition
    (``step.expect``) — a visual/structural assertion about what the frame
    should look like. A weak oracle: it cannot see a partial / phantom /
    duplicate write to the system of record (``docs/LIMITS.md``)."""
    return bool(step.expect)


def has_postcondition_contract(
    step: Step,
    *,
    actuation_path: EffectPath = "gui",
) -> bool:
    """Whether replay can prove the immediate result of this exact action.

    Typed input and option selection have intrinsic GUI read-back contracts.
    An API path cannot borrow that GUI evidence.  Its exact independently read
    effect contract is the target-state contract until a response-contract
    schema is declared and retained explicitly.
    """

    if actuation_path == "api":
        return bool(step.api_binding is not None and step.api_binding.effects)
    return bool(step.expect) or step.action in {
        ActionKind.TYPE,
        ActionKind.SELECT_OPTION,
    }


def has_system_effect(step: Step) -> bool:
    """True when the step declares at least one SYSTEM-OF-RECORD effect
    (``step.effects``) — a typed contract verified against the real system of
    record (an API/DB read), NOT the screen. This is the oracle the ``expect``
    postconditions are blind to (the "5 of 7 silent" transactional faults)."""
    return bool(
        step.effects or (step.api_binding is not None and step.api_binding.effects)
    )


EffectPath = Literal["gui", "api"]


def executable_actuation_paths(step: Step) -> tuple[EffectPath, ...]:
    """Return the exact actuation paths that this step can execute.

    This is the canonical path projection used by admission, qualification,
    policy, and reporting. An absent API binding means GUI-only. The default
    API binding remains dual-path because a proven pre-delivery ``UNAVAILABLE``
    result falls through to GUI. ``on_unavailable='halt'`` removes that GUI
    fallback and makes the binding API-only. A ``web_form`` binding that no
    person admitted is GUI-only: the runtime never runs it.
    """

    binding = step.api_binding
    if binding is None:
        return ("gui",)
    if binding.kind == "web_form" and not binding.admitted():
        # A compiled API step that no person admitted never runs: the
        # replayer runs the recorded GUI steps (docs/API_TIER.md).
        return ("gui",)
    if binding.on_unavailable == "halt":
        return ("api",)
    return ("gui", "api")


@dataclass(frozen=True)
class StepSafetyProjection:
    """Canonical effective-risk and path-effect view of one executable step.

    Safety callers must not independently combine ``step.risk``, GUI effects,
    and API-binding effects: doing so previously made lint, program-mode hosted
    admission, and replay outcome classification disagree. This projection is
    the one shared interpretation of those load-bearing facts.
    """

    effective_risk: Literal["reversible", "irreversible"]
    effect_paths: tuple[tuple[EffectPath, tuple["Effect", ...]], ...]

    @property
    def consequential(self) -> bool:
        return self.effective_risk == "irreversible" or any(
            effects for _path, effects in self.effect_paths
        )

    @property
    def missing_effect_paths(self) -> tuple[EffectPath, ...]:
        return tuple(path for path, effects in self.effect_paths if not effects)


def iter_effect_paths(step: Step) -> Iterable[tuple[EffectPath, list["Effect"]]]:
    """Yield every executable actuation path and its own effect contracts.

    A default API binding is an optional top rung: ``UNAVAILABLE`` falls through
    to GUI actuation. An API-only binding halts instead. Each executable path is
    independently load-bearing; one path's effects never cover another path.
    """

    for path in executable_actuation_paths(step):
        if path == "api":
            assert step.api_binding is not None
            yield path, list(step.api_binding.effects)
        else:
            yield path, list(step.effects)


def path_requires_gui_contracts(step: Step) -> bool:
    """Whether this step can deliver input through the GUI path."""

    return "gui" in executable_actuation_paths(step)


def missing_effect_paths(step: Step) -> list[EffectPath]:
    """Return executable paths that declare no system-of-record effect."""

    return [path for path, effects in iter_effect_paths(step) if not effects]


def all_effect_paths_covered(step: Step) -> bool:
    """Whether every executable path carries its own effect contract."""

    paths = list(iter_effect_paths(step))
    return bool(paths) and all(effects for _path, effects in paths)


def effects_for_actuation(step: Step, actuation: Optional[str]) -> list["Effect"]:
    """Return only the effects for the path that actually delivered input."""

    if actuation == "api":
        return list(step.api_binding.effects) if step.api_binding is not None else []
    return list(step.effects)


def policy_contract_sha256(policy: "Policy") -> str:
    """Canonical digest of every load-bearing policy field."""

    import hashlib
    import json

    encoded = json.dumps(
        policy.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def project_step_safety(
    step: Step,
    workflow: Optional[Workflow] = None,
    *,
    require_current_certification: bool = False,
    certifying_policy: Optional["Policy"] = None,
    certifying_policy_sha256: Optional[str] = None,
) -> StepSafetyProjection:
    """Return the shared effective-risk and path-effect safety projection."""

    return StepSafetyProjection(
        effective_risk=effective_step_risk(
            step,
            workflow,
            require_current_certification=require_current_certification,
            certifying_policy=certifying_policy,
            certifying_policy_sha256=certifying_policy_sha256,
        ),
        effect_paths=tuple(
            (path, tuple(effects)) for path, effects in iter_effect_paths(step)
        ),
    )


def has_operator_risk_override(
    step: Step,
    workflow: Optional[Workflow] = None,
    *,
    require_current_certification: bool = False,
    certifying_policy: Optional["Policy"] = None,
    certifying_policy_sha256: Optional[str] = None,
) -> bool:
    """Whether typed qualification state owns this executable risk decision.

    A prose marker is never authority by itself.  It is only a redundant
    serialization check over an operator-confirmed classification in the
    workflow's qualification project.  Production callers additionally require
    the last passing decision to bind the current project revision, workflow,
    and environment digests.  Missing, stale, or tampered state therefore falls
    back to the conservative risk heuristic.
    """

    if workflow is None or workflow.qualification is None:
        return False
    project = workflow.qualification
    classification = project.action_classifications.get(step.id)
    if classification is None or not classification.operator_confirmed:
        return False
    classification_name = classification.classification.value
    if classification_name == "unknown":
        return False
    runtime_risk = (
        "irreversible"
        if classification_name in {"consequential", "irreversible"}
        else "reversible"
    )
    if (
        step.risk != runtime_risk
        or step.risk_review_required
        or step.risk_explanation != f"operator-qualified override: {runtime_risk}"
    ):
        return False
    if not require_current_certification:
        return True

    from openadapt_flow.qualification import current_certification_matches

    return current_certification_matches(
        workflow,
        policy=certifying_policy,
        policy_contract_digest=certifying_policy_sha256,
    )


def effective_step_risk(
    step: Step,
    workflow: Optional[Workflow] = None,
    *,
    require_current_certification: bool = False,
    certifying_policy: Optional["Policy"] = None,
    certifying_policy_sha256: Optional[str] = None,
) -> Literal["reversible", "irreversible"]:
    """Return the conservative executable risk after a qualified override."""

    from openadapt_flow.risk import requires_per_save_approval

    if requires_per_save_approval(step):
        return "irreversible"
    inferred = classify_step_risk(step)
    if (
        inferred == "irreversible"
        and step.risk != "irreversible"
        and not has_operator_risk_override(
            step,
            workflow,
            require_current_certification=require_current_certification,
            certifying_policy=certifying_policy,
            certifying_policy_sha256=certifying_policy_sha256,
        )
    ):
        return "irreversible"
    return step.risk


def effect_has_idempotency_key(step: Step) -> bool:
    """True when at least one of the step's system-of-record effects carries a
    non-empty idempotency / at-most-once key — the guard that collapses a
    retried or double-delivered submission to a single record instead of a
    silent duplicate write. A key of one field (``idempotency_key``) or of
    several (``composite_key``, such as last name, first name and birth date)
    both count."""
    paths = list(iter_effect_paths(step))
    return bool(paths) and all(
        any(_has_usable_key(effect) for effect in effects) for _path, effects in paths
    )


def _has_usable_key(effect: Any) -> bool:
    """A key whose every field is named and whose every value can be non-empty
    (a run parameter, or a literal that is not blank)."""

    composite = getattr(effect, "composite_key", None) or {}
    if composite:
        selector = dict(composite)
    else:
        key = getattr(effect, "idempotency_key", None)
        if not key:
            return False
        selector = {getattr(effect, "key_field", "") or "": key}

    def usable(value: Any) -> bool:
        if getattr(value, "param", None):
            return True
        literal = getattr(value, "literal", value)
        return isinstance(literal, str) and bool(literal.strip())

    return all(
        isinstance(name, str) and name.strip() and usable(value)
        for name, value in selector.items()
    )


def has_unconfirmed_effect_binding(step: Step) -> bool:
    """True when any of the step's effects is a PLACEHOLDER whose
    system-of-record binding was NOT derivable from the demonstration
    (``Effect.needs_operator_confirmation``). Such an effect names a write the
    compiler refused to invent an endpoint for; certifying it would bless a
    fabricated/unconfirmed binding (the replayer HALTs on it at run time)."""
    effects = [
        effect
        for _path, path_effects in iter_effect_paths(step)
        for effect in path_effects
    ]
    return any(getattr(e, "needs_operator_confirmation", False) for e in effects)


def step_confidence(step: Step) -> float:
    """A compile-time confidence PROXY in ``[0, 1]`` (not a runtime resolution
    confidence — that is only known during replay).

    Deterministic, non-anchored actuations (key, scroll, un-anchored type)
    replay exactly and score ``1.0``. An anchored step scores by how much
    redundant evidence it carries for locating and verifying its target:
    ``+0.5`` a template crop, ``+0.3`` a deterministic structural locator or
    OCR label, ``+0.2`` an armed identity band — so a fully-evidenced click
    reaches ``1.0`` and a template-only click (no locator/label, no identity)
    sits at ``0.5``. Used only by the
    ``require_human_approval_below_confidence`` rule to flag thinly-evidenced
    steps for human sign-off before unattended deployment.
    """
    a = step.anchor
    if a is None:
        return 1.0
    score = 0.0
    if a.template:
        score += 0.5
    if a.structural is not None or a.ocr_text:
        score += 0.3
    if a.context_text or a.structured_identity or a.identity_template:
        score += 0.2
    return min(1.0, score)


def step_tags(
    step: Step,
    workflow: Optional[Workflow] = None,
    *,
    require_current_certification: bool = False,
    certifying_policy: Optional["Policy"] = None,
    certifying_policy_sha256: Optional[str] = None,
) -> set[str]:
    """Semantic tags a policy's ``require_*`` lists can match against (as an
    alternative to raw keywords).

    - ``click`` / ``type`` / ``key`` / ``scroll`` — the action kind.
    - ``irreversible`` / ``reversible`` — the compiled risk; ``write`` is an
      alias of ``irreversible`` (write-shaped consequential action).
    - ``identity_applicable`` — a pre-click identity check applies.
    - ``navigation`` — a benign (reversible) click.
    - ``entity_navigation`` — a benign click that lands on a specific on-screen
      entity/row (identity-applicable): the wrong-entity surface, and the
      practical stand-in for "repeated-structure / entity-navigation steps".
    """
    tags: set[str] = set()
    act = step.action
    if act in _CLICK_ACTIONS:
        tags.update(("click", act.value))
    elif act is ActionKind.DRAG:
        tags.add("drag")
    elif act is ActionKind.TYPE:
        tags.add("type")
    elif act is ActionKind.SELECT_OPTION:
        tags.update(("type", "select_option"))
    elif act in (ActionKind.KEY, ActionKind.HOTKEY):
        tags.update(("key", act.value))
    elif act is ActionKind.SCROLL:
        tags.add("scroll")
    effective_risk = effective_step_risk(
        step,
        workflow,
        require_current_certification=require_current_certification,
        certifying_policy=certifying_policy,
        certifying_policy_sha256=certifying_policy_sha256,
    )
    if effective_risk == "irreversible":
        tags.update(("irreversible", "write"))
    else:
        tags.add("reversible")
    if is_identity_applicable(step):
        tags.add("identity_applicable")
    if act in _CLICK_ACTIONS and effective_risk == "reversible":
        tags.add("navigation")
        # A click the compiler classified as an in-form local edit (its
        # runtime check sealed in the step) stays in the same form: it is
        # not navigation to an entity.
        if is_identity_applicable(step) and not is_local_edit(step):
            tags.add("entity_navigation")
    return tags


def _matches_token(
    step: Step,
    token: str,
    workflow: Optional[Workflow] = None,
    *,
    require_current_certification: bool = False,
    certifying_policy: Optional["Policy"] = None,
) -> bool:
    """True if ``token`` matches ``step`` — either as a semantic tag
    (:func:`step_tags`) or as a word-boundary keyword in the step's text."""
    token = token.strip()
    if not token:
        return False
    if token.lower() in step_tags(
        step,
        workflow,
        require_current_certification=require_current_certification,
        certifying_policy=certifying_policy,
    ):
        return True
    return (
        re.search(rf"\b{re.escape(token)}\b", step_text(step), re.IGNORECASE)
        is not None
    )


def step_matches_any(
    step: Step,
    tokens: list[str],
    workflow: Optional[Workflow] = None,
    *,
    require_current_certification: bool = False,
    certifying_policy: Optional["Policy"] = None,
) -> bool:
    return any(
        _matches_token(
            step,
            token,
            workflow,
            require_current_certification=require_current_certification,
            certifying_policy=certifying_policy,
        )
        for token in tokens
    )


# ---------------------------------------------------------------------------
# Policy schema
# ---------------------------------------------------------------------------


class Policy(BaseModel):
    """A pre-deploy safety policy. Every rule is OPT-IN (a bare policy asserts
    nothing); ``extra="forbid"`` so a mistyped rule key fails loudly rather
    than silently doing nothing — a safety tool must not no-op on a typo.

    Rules:
        prohibit_unarmed_clicks: Fail on any identity-applicable step whose
            pre-click identity check is not armed (would click with NO identity
            verification).
        prohibit_vacuous_postconditions: Fail on any effect-expecting step that
            asserts nothing (empty ``expect`` — a vacuous pass at replay).
        require_identity_for: Every step matching one of these tokens (a
            :func:`step_tags` tag such as ``entity_navigation`` / ``write``, or
            a keyword) MUST be identity-armed.
        require_screen_postconditions_for: Every step matching one of these
            tokens MUST carry at least one SCREEN postcondition (``step.expect``
            — a visual/structural frame assertion). A necessary-but-weak oracle
            (blind to partial/phantom/duplicate system-of-record writes); pair
            it with ``require_system_effects_for`` for writes.
        require_system_effects_for: Every step matching one of these tokens
            (e.g. the ``write`` tag) MUST declare at least one SYSTEM-OF-RECORD
            effect (``step.effects``) — a typed contract verified against the
            real system of record, not the screen. This is the check a clinical
            write needs: a screen assertion alone is the exact weak oracle the
            effect layer replaced.
        require_effects_for_irreversible: Blanket form of
            ``require_system_effects_for``: EVERY step whose compiled risk is
            ``irreversible`` (consequential write) MUST declare at least one
            system-of-record effect. This is the policy-side escalation of the
            linter's ``missing_effect_contract`` advice — the same gap
            ``lint`` reports as a warning FAILS certification when a
            deployment turns this on ("warn vs fail" is the policy's choice,
            per docs/EFFECT_KIT.md).
        require_idempotency_key_for: Every step matching one of these tokens
            (e.g. ``irreversible``) MUST carry a system-of-record effect bearing
            an idempotency / at-most-once key, so a retried or double-delivered
            submission cannot land as a silent duplicate write.
        prohibit_unconfirmed_effect_bindings: Fail on any step carrying a
            PLACEHOLDER effect whose system-of-record binding was NOT derivable
            from the demonstration (``Effect.needs_operator_confirmation``) —
            an unconfirmed/fabricated binding must never be certified.
        require_effect_verification_for: DEPRECATED — retained for backward
            compatibility. Historically named "effect verification" but only
            ever checked the SCREEN postconditions (``step.expect``), NOT the
            system of record. It is now an alias of
            ``require_screen_postconditions_for`` (same check, same field). New
            policies should use ``require_system_effects_for`` (system of
            record) and/or ``require_screen_postconditions_for`` (screen)
            explicitly.
        max_unverified_steps: Maximum number of vacuous (effect-expecting,
            no-postcondition) steps allowed. ``None`` = unlimited.
        require_human_approval_below_confidence: Any step whose compile-time
            confidence proxy (:func:`step_confidence`) is below this threshold
            must be signed off by a human before unattended deployment — the
            bundle is REFUSED until then.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = "unnamed-policy"
    description: str = ""

    prohibit_unarmed_clicks: bool = False
    prohibit_vacuous_postconditions: bool = False
    require_identity_for: list[str] = Field(default_factory=list)
    require_screen_postconditions_for: list[str] = Field(default_factory=list)
    require_system_effects_for: list[str] = Field(default_factory=list)
    require_effects_for_irreversible: bool = False
    require_idempotency_key_for: list[str] = Field(default_factory=list)
    prohibit_unconfirmed_effect_bindings: bool = False
    # DEPRECATED alias of require_screen_postconditions_for (see docstring).
    require_effect_verification_for: list[str] = Field(default_factory=list)
    max_unverified_steps: Optional[int] = None
    require_human_approval_below_confidence: Optional[float] = None


# Built-in example policies live beside this module in ``policies/``.
_BUILTIN_DIR = Path(__file__).parent / "policies"


def _builtin_policy_paths() -> dict[str, Path]:
    """Map each shipped policy stem to its file (built from a directory scan)."""
    if not _BUILTIN_DIR.is_dir():
        return {}
    return {p.stem: p for p in sorted(_BUILTIN_DIR.glob("*.yaml"))}


def builtin_policy_names() -> list[str]:
    """Names (stems) of the shipped example policies."""
    return sorted(_builtin_policy_paths())


def _not_found(source: object) -> FileNotFoundError:
    return FileNotFoundError(
        f"policy {source!r} is neither an existing file nor a built-in "
        f"policy (built-ins: {', '.join(builtin_policy_names()) or 'none'})"
    )


def load_builtin_policy(name: str) -> Policy:
    """Load a shipped policy by name (with or without ``.yaml``).

    Only exact built-in stems are accepted, and the file comes from a scan of
    the built-in directory -- never from a path built out of ``name`` -- so an
    untrusted name (for example a console query parameter) cannot reach any
    other file. Use this, not :func:`load_policy`, for untrusted input.

    Raises:
        FileNotFoundError: If ``name`` is not a built-in policy.
        ValueError: If the shipped YAML is malformed or violates the schema.
    """
    stem = name[: -len(".yaml")] if name.endswith(".yaml") else name
    path = _builtin_policy_paths().get(stem)
    if path is None:
        raise _not_found(name)
    return _load_policy_file(path)


def load_policy(source: str | Path) -> Policy:
    """Load a :class:`Policy` from a YAML file path, or by built-in name.

    For operator-supplied input (the CLI). ``source`` is resolved as: an
    existing file path first, else a shipped built-in name (with or without
    ``.yaml``; see :func:`builtin_policy_names` and :func:`load_builtin_policy`).

    Raises:
        FileNotFoundError: If neither a file nor a built-in matches.
        ValueError: If the YAML is malformed or violates the schema (an
            unknown rule key, a wrong type).
    """
    path = Path(source)
    if path.is_file():
        return _load_policy_file(path)
    try:
        return load_builtin_policy(str(source))
    except FileNotFoundError:
        raise _not_found(source) from None


def _load_policy_file(path: Path) -> Policy:
    import yaml

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:  # pragma: no cover - passthrough
        raise ValueError(f"could not parse policy YAML {path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(
            f"policy {path} must be a YAML mapping, got {type(data).__name__}"
        )
    try:
        return Policy.model_validate(data)
    except Exception as e:
        raise ValueError(f"invalid policy {path}: {e}") from e


# ---------------------------------------------------------------------------
# Certifier
# ---------------------------------------------------------------------------


class Violation(BaseModel):
    """A single policy violation."""

    rule: str
    step_id: Optional[str] = None
    reason: str


class CertifyReport(BaseModel):
    """Structured pass/fail outcome of certifying a bundle against a policy."""

    policy_name: str
    workflow_name: str
    passed: bool
    n_steps: int
    violations: list[Violation] = Field(default_factory=list)

    def render(self) -> str:
        """Human-readable multi-line report."""
        head = (
            f"{'PASS' if self.passed else 'FAIL'}: "
            f"workflow {self.workflow_name!r} vs policy {self.policy_name!r} "
            f"({self.n_steps} steps)"
        )
        if self.passed:
            name = self.policy_name
            lines = [head, f"  no violations: passes the {name!r} policy."]
            if name == "permissive":
                lines.append(
                    "  'permissive' is a minimal smoke check. It doesn't require a "
                    "record check, so a governed run under 'clinical-write' may "
                    "still refuse this program."
                )
            else:
                lines.append(
                    "  That covers this policy's rules only. A governed run checks "
                    "the program again before it acts."
                )
            return "\n".join(lines)
        lines = [head, f"  {len(self.violations)} violation(s):"]
        for v in self.violations:
            where = f"[{v.step_id}] " if v.step_id else ""
            lines.append(f"  - ({v.rule}) {where}{v.reason}")
        return "\n".join(lines)


def evaluate_policy(
    workflow: Workflow,
    policy: Policy,
    *,
    require_current_risk_certification: bool = False,
) -> CertifyReport:
    """Certify ``workflow`` against ``policy`` → a structured pass/fail report.

    Pure function of the compiled bundle and the policy; runs nothing. A report
    with an empty ``violations`` list (``passed=True``) means the bundle
    passes THIS POLICY, not that it is safe in the absolute
    (``docs/LIMITS.md`` still governs the residual runtime risks).
    """
    violations: list[Violation] = []

    # Traverse EVERY action the bundle can execute — the linear ``steps`` list
    # for a v0 bundle, or every ACTION state across ``program`` + ``subflows``
    # for a program-mode bundle (whose ``steps`` is typically empty). Iterating
    # ``workflow.steps`` alone would certify a state-machine bundle full of
    # unsafe writes as vacuously clean (P0). See ``traversal.iter_workflow_steps``.
    steps = list(iter_workflow_steps(workflow))

    for step in steps:
        projection = project_step_safety(
            step,
            workflow,
            require_current_certification=require_current_risk_certification,
            certifying_policy=policy,
        )
        override_bound = has_operator_risk_override(
            step,
            workflow,
            require_current_certification=require_current_risk_certification,
            certifying_policy=policy,
        )
        risk_explanation = step.risk_explanation
        unbound_claimed_override = (
            risk_explanation is not None
            and risk_explanation.startswith("operator-qualified override:")
            and not override_bound
        )
        effective_risk = projection.effective_risk
        if step.risk_review_required or unbound_claimed_override:
            violations.append(
                Violation(
                    rule="require_reviewed_action_risk",
                    step_id=step.id,
                    reason=(
                        "write-shaped action risk has no current, bound operator "
                        "classification — qualification must apply and certify "
                        "an explicit risk override"
                        + (
                            f" ({step.risk_explanation})"
                            if step.risk_explanation
                            else ""
                        )
                    ),
                )
            )

        executable_paths = executable_actuation_paths(step)

        if (
            policy.prohibit_unarmed_clicks
            and "gui" in executable_paths
            and is_identity_applicable(step)
        ):
            if not is_identity_armed(step):
                violations.append(
                    Violation(
                        rule="prohibit_unarmed_clicks",
                        step_id=step.id,
                        reason=(
                            "identity-applicable step is UNARMED — would act "
                            "with no identity verification"
                            + (
                                f" ({step.identity_unarmed_reason})"
                                if step.identity_unarmed_reason
                                else ""
                            )
                        ),
                    )
                )

        if policy.prohibit_vacuous_postconditions and is_vacuous(step):
            violations.append(
                Violation(
                    rule="prohibit_vacuous_postconditions",
                    step_id=step.id,
                    reason=(
                        f"{step.action.value} step asserts no postcondition — "
                        "passes vacuously at replay"
                    ),
                )
            )

        if policy.require_identity_for and step_matches_any(
            step,
            policy.require_identity_for,
            workflow,
            require_current_certification=require_current_risk_certification,
            certifying_policy=policy,
        ):
            missing_identity_paths = []
            if "gui" in executable_paths and not (
                is_identity_applicable(step) and is_identity_armed(step)
            ):
                missing_identity_paths.append("gui")
            if "api" in executable_paths and (
                step.api_binding is None or not step.api_binding.identity
            ):
                missing_identity_paths.append("api")
            if missing_identity_paths:
                violations.append(
                    Violation(
                        rule="require_identity_for",
                        step_id=step.id,
                        reason=(
                            "step matches require_identity_for but has no exact "
                            "identity contract for executable path(s): "
                            + ", ".join(missing_identity_paths)
                        ),
                    )
                )

        # SCREEN postconditions (step.expect): a visual/structural frame
        # assertion. ``require_effect_verification_for`` is the DEPRECATED name
        # for this same check (it never inspected the system of record); it is
        # honoured as an alias so old policies keep working.
        if policy.require_screen_postconditions_for and step_matches_any(
            step,
            policy.require_screen_postconditions_for,
            workflow,
            require_current_certification=require_current_risk_certification,
            certifying_policy=policy,
        ):
            if "gui" in executable_paths and not has_screen_postcondition(step):
                violations.append(
                    Violation(
                        rule="require_screen_postconditions_for",
                        step_id=step.id,
                        reason=(
                            "step matches require_screen_postconditions_for but "
                            "carries no screen postcondition (step.expect) to "
                            "verify what appeared on screen"
                        ),
                    )
                )

        if policy.require_effect_verification_for and step_matches_any(
            step,
            policy.require_effect_verification_for,
            workflow,
            require_current_certification=require_current_risk_certification,
            certifying_policy=policy,
        ):
            if "gui" in executable_paths and not has_screen_postcondition(step):
                violations.append(
                    Violation(
                        rule="require_effect_verification_for",
                        step_id=step.id,
                        reason=(
                            "step matches require_effect_verification_for "
                            "(DEPRECATED: checks the SCREEN postcondition only, "
                            "not the system of record — use "
                            "require_system_effects_for) but carries no "
                            "screen postcondition"
                        ),
                    )
                )

        # SYSTEM-OF-RECORD effects (step.effects): the real oracle a
        # consequential write needs. A screen postcondition alone cannot see a
        # partial / phantom / duplicate / lost-update write (P0-2).
        if policy.require_system_effects_for and step_matches_any(
            step,
            policy.require_system_effects_for,
            workflow,
            require_current_certification=require_current_risk_certification,
            certifying_policy=policy,
        ):
            missing_paths = list(projection.missing_effect_paths)
            if missing_paths:
                violations.append(
                    Violation(
                        rule="require_system_effects_for",
                        step_id=step.id,
                        reason=(
                            "step matches require_system_effects_for but "
                            "declares no system-of-record effect for executable "
                            f"path(s): {', '.join(missing_paths)} — one path's "
                            "contract cannot cover another"
                        ),
                    )
                )

        # Blanket consequential-write coverage (kit): every irreversible step
        # must carry an effect contract, full stop — the certify-time "fail"
        # escalation of the linter's missing_effect_contract "warn".
        if (
            policy.require_effects_for_irreversible
            and effective_risk == "irreversible"
            and projection.missing_effect_paths
        ):
            violations.append(
                Violation(
                    rule="require_effects_for_irreversible",
                    step_id=step.id,
                    reason=(
                        "step is an IRREVERSIBLE write but declares no "
                        "system-of-record effect on every executable path — "
                        "without a "
                        "declared effect contract and a configured verifier "
                        "the runtime falls back to screen evidence, which "
                        "cannot see a partial / phantom / duplicate / "
                        "lost-update write"
                    ),
                )
            )

        if policy.require_idempotency_key_for and step_matches_any(
            step,
            policy.require_idempotency_key_for,
            workflow,
            require_current_certification=require_current_risk_certification,
            certifying_policy=policy,
        ):
            if not effect_has_idempotency_key(step):
                violations.append(
                    Violation(
                        rule="require_idempotency_key_for",
                        step_id=step.id,
                        reason=(
                            "step matches require_idempotency_key_for but no "
                            "declared system-of-record effect carries an "
                            "idempotency key — a retried/duplicated submission "
                            "could land as a silent duplicate write"
                        ),
                    )
                )

        if (
            policy.prohibit_unconfirmed_effect_bindings
            and has_unconfirmed_effect_binding(step)
        ):
            violations.append(
                Violation(
                    rule="prohibit_unconfirmed_effect_bindings",
                    step_id=step.id,
                    reason=(
                        "step carries a PLACEHOLDER effect whose "
                        "system-of-record binding was not derivable from the "
                        "demonstration (needs_operator_confirmation) — an "
                        "unconfirmed/fabricated binding must not be certified"
                    ),
                )
            )

        thr = policy.require_human_approval_below_confidence
        if thr is not None:
            conf = step_confidence(step)
            if conf < thr:
                violations.append(
                    Violation(
                        rule="require_human_approval_below_confidence",
                        step_id=step.id,
                        reason=(
                            f"compile-time confidence {conf:.2f} < {thr:.2f} — "
                            "requires human approval before unattended deployment"
                        ),
                    )
                )

    # A record-selecting click (Step.target_param) cannot be qualified yet:
    # any policy that demands identity refuses it, with a plain reason.
    if policy.prohibit_unarmed_clicks or policy.require_identity_for:
        from openadapt_flow.runtime.target_param import UNQUALIFIED_SELECTION_REASON

        for step in steps:
            if step.target_param is not None:
                violations.append(
                    Violation(
                        rule="unqualified_record_selection",
                        step_id=step.id,
                        reason=UNQUALIFIED_SELECTION_REASON,
                    )
                )

    if policy.max_unverified_steps is not None:
        vacuous = [s.id for s in steps if is_vacuous(s)]
        if len(vacuous) > policy.max_unverified_steps:
            violations.append(
                Violation(
                    rule="max_unverified_steps",
                    step_id=None,
                    reason=(
                        f"{len(vacuous)} vacuous (no-postcondition) steps exceed "
                        f"the limit of {policy.max_unverified_steps}: "
                        f"{', '.join(vacuous)}"
                    ),
                )
            )

    return CertifyReport(
        policy_name=policy.name,
        workflow_name=workflow.name,
        passed=not violations,
        n_steps=len(steps),
        violations=violations,
    )


# ---------------------------------------------------------------------------
# Linter
# ---------------------------------------------------------------------------

SEVERITY_ORDER = {"info": 0, "warn": 1, "error": 2}


class Finding(BaseModel):
    """A single lint finding (policy-independent coverage advice)."""

    severity: str  # "info" | "warn" | "error"
    code: str
    step_id: Optional[str] = None
    message: str
    #: Write-ordering findings only: the step order the lint suggests. Advice;
    #: lint never reorders a bundle.
    suggested_order: Optional[list[str]] = None


class LintReport(BaseModel):
    """Coverage-gap report for a bundle."""

    workflow_name: str
    n_steps: int
    findings: list[Finding] = Field(default_factory=list)
    #: Effect-contract coverage over the bundle's CONSEQUENTIAL
    #: (``risk == "irreversible"``) steps: how many there are, and how many
    #: declare at least one system-of-record effect (``step.effects``). The
    #: kit's headline number — a consequential step with no declared effect
    #: falls back to screen evidence at run time.
    consequential_steps: int = 0
    effect_covered_consequential_steps: int = 0
    #: Pixel-identity coverage over the bundle's IDENTITY-ARMED steps: how
    #: many there are, and how many carry a compiler-emitted identifier crop
    #: (``anchor.identifier_crop``) arming the pixel-compare identity tier on
    #: remote-display/pixel replays. An armed step WITHOUT a crop still
    #: verifies identity on the structured/OCR tiers where available, but on
    #: a pixel-only substrate its wrong-record defense leans on the OCR band
    #: alone (docs/LIMITS.md); ``Step.identifier_crop_missing_reason`` says
    #: why the crop is absent.
    identity_armed_steps: int = 0
    identifier_crop_armed_steps: int = 0

    @property
    def effect_coverage(self) -> Optional[float]:
        """Fraction of consequential steps carrying an effect contract.

        ``None`` when the bundle has no consequential steps (coverage of
        nothing is not 100%).
        """
        if self.consequential_steps == 0:
            return None
        return self.effect_covered_consequential_steps / self.consequential_steps

    @property
    def identifier_crop_coverage(self) -> Optional[float]:
        """Fraction of identity-armed steps carrying a pixel identifier crop.

        ``None`` when the bundle has no identity-armed steps (coverage of
        nothing is not 100%).
        """
        if self.identity_armed_steps == 0:
            return None
        return self.identifier_crop_armed_steps / self.identity_armed_steps

    @property
    def max_severity(self) -> str:
        if not self.findings:
            return "info"
        return max(self.findings, key=lambda f: SEVERITY_ORDER[f.severity]).severity

    def blocking_findings(
        self, *, strict: bool, pixel_replay: bool = False
    ) -> list[Finding]:
        """The findings that fail lint at this strictness.

        The one place lint's severity model becomes a gate: ``error`` always
        fails, and ``strict`` also fails on ``warn``. ``info`` is advice (for
        example ``missing_identifier_crop`` on a step whose structured
        identity owns the check) and does not fail lint, with one exception:
        ``pixel_replay`` (a remote-display target such as RDP or Citrix) keeps
        ``missing_identifier_crop`` blocking, because there the crop is the
        only pixel identity evidence.
        """
        threshold = SEVERITY_ORDER["warn" if strict else "error"]
        return [
            f
            for f in self.findings
            if SEVERITY_ORDER[f.severity] >= threshold
            or (pixel_replay and f.code == "missing_identifier_crop")
        ]

    def counts(self) -> dict[str, int]:
        out = {"info": 0, "warn": 0, "error": 0}
        for f in self.findings:
            out[f.severity] += 1
        return out

    def render(self) -> str:
        """Human-readable report; findings ordered most-severe first."""
        c = self.counts()
        head = (
            f"lint {self.workflow_name!r} ({self.n_steps} steps): "
            f"{c['error']} error, {c['warn']} warn, {c['info']} info"
        )
        icon = {"error": "✗", "warn": "!", "info": "·"}
        ordered = sorted(
            self.findings,
            key=lambda f: (-SEVERITY_ORDER[f.severity], f.step_id or ""),
        )
        lines = [head]
        coverage = self.effect_coverage
        if coverage is None:
            lines.append("  effect coverage: n/a (no consequential/irreversible steps)")
        else:
            lines.append(
                f"  effect coverage: {self.effect_covered_consequential_steps}"
                f"/{self.consequential_steps} consequential step(s) declare a "
                f"system-of-record effect ({coverage:.0%})"
            )
        idcrop = self.identifier_crop_coverage
        if idcrop is None:
            lines.append("  pixel identity coverage: n/a (no identity-armed steps)")
        else:
            lines.append(
                f"  pixel identity coverage: {self.identifier_crop_armed_steps}"
                f"/{self.identity_armed_steps} identity-armed step(s) carry an "
                f"identifier crop ({idcrop:.0%})"
            )
        if not ordered:
            lines.append("  no coverage gaps found.")
        for f in ordered:
            where = f"[{f.step_id}] " if f.step_id else ""
            lines.append(
                f"  {icon[f.severity]} {f.severity:5} ({f.code}) {where}{f.message}"
            )
        return "\n".join(lines)


def lint_workflow(
    workflow: Workflow,
    *,
    require_current_risk_certification: bool = False,
    certifying_policy: Optional[Policy] = None,
) -> LintReport:
    """Report a compiled bundle's coverage GAPS with a severity each.

    Policy-independent. Findings (severity depends on the step's risk — a gap on
    a consequential/irreversible step is an ``error``, the same gap on a benign
    step a ``warn``):

    - ``unarmed_click`` — an identity-applicable step that clicks with no
      identity verification.
    - ``vacuous_postcondition`` — an effect-expecting step that asserts nothing.
    - ``under_classified_risk`` — a step whose text looks write-shaped but that
      compiled ``reversible`` (typically a bundle predating auto risk-
      classification; recompile or set ``risk_overrides``). Always ``warn``.
    - ``risk_review_required`` — an ambiguous icon-only/unlabelled action whose
      classification has not been explicitly reviewed. Always ``error``;
      certification also refuses it under every policy.
    - ``missing_effect_contract`` — a CONSEQUENTIAL (irreversible) step that
      declares no system-of-record effect (``step.effects``): the runtime then
      falls back to screen evidence for that write. Always ``warn`` here
      (advice); a policy escalates the same gap to a certification FAILURE via
      ``require_effects_for_irreversible`` (warn-vs-fail is policy-configurable).
    - ``same_channel_oracle`` — a CONSEQUENTIAL write whose effect oracle is
      the same channel as the acting surface (same page session, screenshot,
      or banner). On-screen success and on-screen read-back are this gap;
      an independent API, SQL, second-session, or file read is clean. Always
      ``warn`` here. Runtime still refuses ``VERIFIED`` without an independent
      system-of-record read.
    - ``submit_binding`` (``info``) — a consequential click on an unlabeled
      control carries a recorded binding to the form it submits; the run
      verifies it before clicking (see :mod:`openadapt_flow.submit_binding`).
    - ``submit_binding_unbound`` — the compiler could not bind such a click
      (for example, two unlabeled controls follow the filled fields). The
      run refuses the click. ``error`` on a consequential step.
    - ``missing_identifier_crop`` — an IDENTITY-ARMED step with no pixel
      identifier crop (``anchor.identifier_crop``): on a remote-display/pixel
      replay (Citrix/RDP) the pixel-compare identity tier abstains and the
      wrong-record defense leans on the OCR band alone. ``warn`` when the
      step's identity rests ONLY on the OCR band (a pixel recording compiled
      without a crop — recompile with the current compiler, or mark the
      region with ``record --identifier``); ``info`` when structured identity
      covers the step (the crop only matters for a cross-substrate pixel
      replay).

    The report also carries the bundle's effect-contract coverage over its
    consequential steps (``consequential_steps`` /
    ``effect_covered_consequential_steps`` / ``effect_coverage``) and its
    pixel-identity coverage over its identity-armed steps
    (``identity_armed_steps`` / ``identifier_crop_armed_steps`` /
    ``identifier_crop_coverage``).
    """
    findings: list[Finding] = []
    consequential = 0
    effect_covered = 0
    identity_armed = 0
    idcrop_armed = 0
    consequential_ids: set[str] = set()
    # Same canonical traversal the certifier uses: lint a program-mode bundle's
    # graph/subflow action states, not just its (often empty) linear steps.
    steps = list(iter_workflow_steps(workflow))
    for step in steps:
        projection = project_step_safety(
            step,
            workflow,
            require_current_certification=require_current_risk_certification,
            certifying_policy=certifying_policy,
        )
        effective_risk = projection.effective_risk
        irreversible = projection.consequential
        if irreversible:
            consequential_ids.add(step.id)

        if step.risk_review_required:
            findings.append(
                Finding(
                    severity="error",
                    code="risk_review_required",
                    step_id=step.id,
                    message=(
                        "ambiguous action risk requires an explicit qualification "
                        "override before certification"
                        + (
                            f" ({step.risk_explanation})"
                            if step.risk_explanation
                            else ""
                        )
                    ),
                )
            )

        if irreversible:
            consequential += 1
            missing_paths = list(projection.missing_effect_paths)
            if not missing_paths:
                effect_covered += 1
            else:
                findings.append(
                    Finding(
                        severity="warn",
                        code="missing_effect_contract",
                        step_id=step.id,
                        message=(
                            f"{step.action.value} is an IRREVERSIBLE write "
                            "with no declared system-of-record effect on "
                            f"executable path(s): {', '.join(missing_paths)} — "
                            "that path would fall back to screen evidence "
                            "(blind to "
                            "partial/phantom/duplicate/lost-update faults); "
                            "declare an effect contract, or certify with "
                            "require_effects_for_irreversible to make this a "
                            "hard failure"
                        ),
                    )
                )
            same_channel_paths = [
                path
                for path, effects in projection.effect_paths
                if not any(
                    declared_effect_is_independent_read(effect) for effect in effects
                )
            ]
            if same_channel_paths:
                findings.append(
                    Finding(
                        severity="warn",
                        code="same_channel_oracle",
                        step_id=step.id,
                        message=(
                            f"{step.action.value} is an IRREVERSIBLE write "
                            "whose effect oracle shares the acting surface on "
                            "executable path(s): "
                            f"{', '.join(same_channel_paths)} (same page "
                            "session, screenshot, or banner) — an independent "
                            "API, SQL, second-session, or file read is required"
                        ),
                    )
                )

        if is_identity_applicable(step) and not is_identity_armed(step):
            reason = step.identity_unarmed_reason or (
                "no identity context recorded at compile time"
            )
            findings.append(
                Finding(
                    severity="error" if irreversible else "warn",
                    code="unarmed_click",
                    step_id=step.id,
                    message=(
                        f"{step.action.value} proceeds with NO identity check "
                        f"({reason})"
                        + (" — and it is an IRREVERSIBLE write" if irreversible else "")
                    ),
                )
            )

        if step.submit_binding is not None:
            from openadapt_flow.submit_binding import describe_submit_binding

            findings.append(
                Finding(
                    severity="info",
                    code="submit_binding",
                    step_id=step.id,
                    message=(
                        "unlabeled control bound to the form it submits: "
                        f"{describe_submit_binding(step.submit_binding)}. A "
                        "browser run checks the same binding before it clicks "
                        "and refuses if it differs"
                    ),
                )
            )
        elif step.submit_binding_unbound_reason is not None:
            findings.append(
                Finding(
                    severity="error" if irreversible else "warn",
                    code="submit_binding_unbound",
                    step_id=step.id,
                    message=(
                        f"{step.action.value} on an unlabeled control could not "
                        "be bound to the form it submits "
                        f"({step.submit_binding_unbound_reason}); a run refuses "
                        "this click"
                    ),
                )
            )

        if is_identity_applicable(step) and is_identity_armed(step):
            identity_armed += 1
            if has_identifier_crop(step):
                idcrop_armed += 1
            else:
                structured = has_structured_identity(step)
                why = step.identifier_crop_missing_reason or (
                    "compiled before identifier-crop emission — recompile to "
                    "capture one"
                )
                findings.append(
                    Finding(
                        # Band-only identity on a pixel replay is exactly the
                        # under-armed Citrix/RDP case -> warn. With structured
                        # identity the crop only matters for a cross-substrate
                        # pixel replay -> info.
                        severity="info" if structured else "warn",
                        code="missing_identifier_crop",
                        step_id=step.id,
                        message=(
                            f"{step.action.value} carries no pixel identifier "
                            f"crop ({why}) — on a remote-display/pixel replay "
                            "the pixel-compare identity tier abstains and "
                            "wrong-record detection leans on the "
                            + (
                                "OCR band alone"
                                if not structured
                                else "OCR band (structured identity does not "
                                "cross the pixel boundary)"
                            )
                        ),
                    )
                )

        if is_vacuous(step):
            findings.append(
                Finding(
                    severity="error" if irreversible else "warn",
                    code="vacuous_postcondition",
                    step_id=step.id,
                    message=(
                        f"{step.action.value} step asserts no postcondition — "
                        "passes vacuously at replay"
                        + (" (IRREVERSIBLE write)" if irreversible else "")
                    ),
                )
            )

        if step.risk != "irreversible" and effective_risk == "irreversible":
            findings.append(
                Finding(
                    severity="warn",
                    code="under_classified_risk",
                    step_id=step.id,
                    message=(
                        "text looks write-shaped but the step is marked "
                        "reversible (recompile to auto-classify, or set "
                        "risk_overrides)"
                    ),
                )
            )

    from openadapt_flow.after_stop import (
        undo_declaration_problems,
        write_ordering_findings,
    )

    for ordering in write_ordering_findings(workflow, consequential_ids):
        findings.append(
            Finding(
                severity="warn",
                code=ordering.code,
                step_id=ordering.step_id,
                message=ordering.message,
                suggested_order=ordering.suggested_order,
            )
        )
    for undo_id, code, problem in undo_declaration_problems(workflow):
        findings.append(
            Finding(
                severity="error",
                code=code,
                step_id=None,
                message=f"undo {undo_id!r} {problem}",
            )
        )

    return LintReport(
        workflow_name=workflow.name,
        n_steps=len(steps),
        findings=findings,
        consequential_steps=consequential,
        effect_covered_consequential_steps=effect_covered,
        identity_armed_steps=identity_armed,
        identifier_crop_armed_steps=idcrop_armed,
    )
