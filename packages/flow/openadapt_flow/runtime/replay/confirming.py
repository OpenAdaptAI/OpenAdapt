# mypy: disable-error-code="empty-body"
"""Moved replayer code.

Moved verbatim from ``openadapt_flow.runtime.replayer.Replayer`` by
scripts/extract_mixin.py (docs/design/DECOMPOSITION.md, section 4.1).
``_ConfirmingHost`` declares, for mypy only, what this code reads from the
Replayer it is mixed into.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional  # noqa: F401

from openadapt_flow.backend import NativeSelectBackend, StructuralBackend
from openadapt_flow.ir import ActionDeliveryUncertainty, ActionKind, Region
from openadapt_flow.run_gate import is_consequential
from openadapt_flow.runtime import clinic_hooks as _clinic_hooks
from openadapt_flow.runtime import clock_checks as _clock_checks
from openadapt_flow.runtime import identity as identity_mod
from openadapt_flow.runtime import semantic_gates as _semantic_gates
from openadapt_flow.runtime.authorization import (
    runtime_param_text,
    runtime_params_for_gui,
)
from openadapt_flow.runtime.program_predicates import evaluate_program_predicate
from openadapt_flow.runtime.replay._shared import (
    _PAGE_SCALE_BAND,
    FIELD_REGION_HEIGHT,
    FIELD_REGION_PAD,
    MASKED_FIELD_REGION_WIDTH,
    MASKED_MIN_CONFIDENCE,
    MASKED_NEW_TEXT_SLACK,
    MASKED_REPEAT_FRACTION,
    PC_STRUCTURAL_TEMPLATE_THRESHOLD,
    PC_TEMPLATE_SEARCH_PAD,
    PC_TEMPLATE_THRESHOLD,
    _frame_viewport,
    _uniform_page_scale,
)
from openadapt_flow.runtime.resolver import pad_region
from openadapt_flow.runtime.row_dates import _row_dates
from openadapt_flow.runtime.step_timing import timed_span
from openadapt_flow.runtime.typed_echo import read_typed_echo

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Callable, Mapping

    from openadapt_flow.backend import Backend
    from openadapt_flow.ir import (
        Point,
        Predicate,
        Resolution,
        Step,
        StepResult,
        Workflow,
    )
    from openadapt_flow.runtime.authorization import (
        GovernedRunAuthorization,
        RuntimeParamScalar,
    )
    from openadapt_flow.runtime.effects import EffectVerifier
    from openadapt_flow.runtime.replay._shared import _DeliveryResultT

#: Words that, directly before a recorded ``region_stable`` text run, flip
#: its meaning ("Not saved", "Un-approved", "No errors"). A live run preceded
#: by one the recording lacked does not hold.
_REGION_NEGATIONS = frozenset(
    {
        "not",
        "no",
        "non",
        "un",
        "in",
        "im",
        "ir",
        "il",
        "dis",
        "never",
        "cannot",
        "cant",
        "isnt",
        "wasnt",
        "arent",
        "dont",
        "didnt",
        "without",
    }
)
#: Word prefixes OCR may split off a negated word ("Un-approved", "in complete");
#: they negate only when they directly precede the matched run.
_REGION_NEG_PREFIXES = frozenset({"non", "un", "in", "im", "ir", "il", "dis"})
#: Outcome words that flip a status within a few tokens on either side
#: ("Saved failed", "Approved: No", "Not yet complete").
_REGION_FAILURES = frozenset(
    {
        "fail",
        "failed",
        "failure",
        "error",
        "errors",
        "unsuccessful",
        "rejected",
        "denied",
        "declined",
        "invalid",
        "cancelled",
        "canceled",
        "pending",
        "yet",
    }
)
#: Tokens a matched run may not sit next to: a number with its sign, currency,
#: decimal or thousands separators kept whole ("-10", "10.5", ",000") or a word.
_REGION_TOKEN_RE = (
    r"[-+\u2212]?[$\u20ac\u00a3\u00a5]?[.,]?\d+(?:[.,]\d+)*|[^\W\d_]+|\d+"
)
_REGION_WINDOW = 3


class _ConfirmingHost:
    _asset_bytes: Any

    def _cancel_guarded_keyboard(self) -> None: ...
    def _deliver_backend_call(
        self, result: StepResult, call: Callable[[], _DeliveryResultT]
    ) -> _DeliveryResultT: ...
    def _delivery_authorization_refusal(
        self,
        workflow: Workflow,
        params: Mapping[str, RuntimeParamScalar],
        step: Step,
        result: StepResult,
        *,
        interstitial: bool = False,
        api_delivery: bool = False,
    ) -> Optional[str]: ...
    @staticmethod
    def _describe_predicate(pred: Predicate) -> str: ...
    def _fresh_actuation_authorization_refusal(
        self, workflow: Workflow, params: Mapping[str, RuntimeParamScalar], step: Step
    ) -> Optional[str]: ...

    _governed_asset_mutation: Optional[str]
    _handle_interstitials: Any
    _refocus_landing_gate: Any
    _last_duplicate_check: Optional[Any]
    _last_settle_settled: Optional[bool]
    _last_duplicate_outcome: Optional[str]
    _mapped_selection_readback_region: Any
    _pc_page_scale: Any
    _pc_scaled_match: Any

    def _profile_runtime_refusal(self, workflow: Workflow) -> Optional[str]: ...
    def _record_dry_run_preconditions(self, step: Step, result: StepResult) -> None: ...

    _require_qualification_environment_current: Any

    def _resolve_step(
        self,
        step: Step,
        screen_png: bytes,
        bundle_dir: Path,
        workflow: Workflow,
        *,
        allow_grounder: bool = True,
        allow_target_ocr: bool = True,
    ) -> tuple[Optional[Resolution], Optional[Region], Optional[str]]: ...
    def _revalidate_consequential_actuation(
        self,
        step: Step,
        resolution: Optional[Resolution],
        matched_region: Optional[Region],
        before_png: bytes,
        params: Mapping[str, RuntimeParamScalar],
        workflow: Workflow,
        bundle_dir: Path,
        result: StepResult,
        *,
        run_dir: Path,
        arm_keyboard: bool = False,
    ) -> tuple[Optional[Resolution], Optional[Region], bytes, Optional[str]]: ...

    _settle_seeded: Any

    def _save_step_png(
        self, run_dir: Path, step_id: str, suffix: str, png: bytes
    ) -> str: ...
    def _step_needs_consequential_revalidation(
        self, step: Step, workflow: Workflow
    ) -> bool: ...

    backend: Backend
    clock: Optional[Callable[[], datetime]]
    effect_verifier: Optional[EffectVerifier]
    governed_authorization: Optional[GovernedRunAuthorization]
    poll_interval_s: float
    require_settled: bool
    settle_readiness_timeout_s: float
    state_verifier: Optional[Any]
    vision: Any


if TYPE_CHECKING:
    _Base = _ConfirmingHost
else:
    _Base = object


class Confirming(_Base):
    """Moved replayer code."""

    def _apply_step_gates(
        self,
        step: Step,
        before_png: bytes,
        bundle_dir: Path,
        params: Mapping[str, RuntimeParamScalar],
        result: StepResult,
        workflow: Optional[Workflow] = None,
    ) -> tuple[bool, Optional[str], bytes]:
        """Evaluate readiness, interstitials, guard, then wait_until before acting.

        Runs in state-dependency order, all model-free:

        1. **readiness** (``require_settled``) - refuse to act on a frame that
           never settled (still-loading / mid-transition); HALT gracefully.
        2. **interstitials** - a KNOWN reversible, non-consequential overlay on
           the entry frame gets one audited dismissal plus declared clearance
           verification, or HALTs before the workflow action.
        3. **guard** (precondition) on the entry frame - unmet HALTs (default)
           or SKIPs (``on_unmet="skip"``).
        4. **wait_until** (readiness predicate) - polled, bounded, HALT on
           timeout (never proceed-anyway).

        Returns ``(proceed, error, before_png)``:

        - ``(True, None, frame)`` - proceed to resolve/act (frame may have been
          re-settled while polling a wait_until predicate).
        - ``(False, None, frame)`` - the guard was unmet with ``on_unmet="skip"``:
          the step is a no-op success (caller marks it ``skipped``).
        - ``(False, error, frame)`` - HALT: an un-ready screen, a blocking /
          undismissable interstitial, an unmet ``halt`` guard, or a
          ``wait_until`` predicate that never held within its bound (fail-safe;
          the run NEVER proceeds-anyway on an unmet readiness predicate).

        Model-free: predicates are evaluated by :meth:`_predicate_holds`.
        """
        if workflow is not None:
            profile_refusal = self._profile_runtime_refusal(workflow)
            if profile_refusal is not None:
                result.safety_halt = True
                result.failure_category = "governed_refusal"
                return (
                    False,
                    f"{profile_refusal} at the actuation boundary — refusing "
                    "to act; run aborted",
                    before_png,
                )
        # (1) Readiness: never act on a frame that never settled.
        before_png, readiness_error, settled = self._wait_starting_state_settled(
            before_png, step
        )
        result.starting_state_settled = settled
        if readiness_error is not None:
            # Like an interstitial refusal, a not-ready starting state is a
            # safety halt. A program on_exception edge must not convert the
            # explicit refusal into a successful terminal outcome.
            result.safety_halt = True
            return False, readiness_error, before_png

        has_interstitials = workflow is not None and bool(workflow.interstitials)
        before_png, modal_error = _clinic_hooks.run_clinical_modal_guard(
            self, step, before_png, result, before_interstitial=has_interstitials
        )
        if modal_error is not None:
            result.safety_halt = True
            return False, modal_error, before_png

        # (2) Interstitials: dismiss a KNOWN overlay, or HALT gracefully.
        before_png, interstitial_error = self._handle_interstitials(
            step,
            before_png,
            bundle_dir,
            params,
            result,
            result.interstitial_actions,
            workflow,
        )
        if interstitial_error is not None:
            # An interstitial refusal is a state-safety halt, not an ordinary
            # workflow exception a program on_exception edge may turn into a
            # successful outcome after an uncertain/blocked pre-action state.
            result.safety_halt = True
            return False, interstitial_error, before_png

        if has_interstitials or result.interstitial_actions:
            before_png, modal_error = _clinic_hooks.run_clinical_modal_guard(
                self, step, before_png, result
            )
            if modal_error is not None:
                result.safety_halt = True
                return False, modal_error, before_png

        # Guard (precondition) on the entry frame.
        guard_holds = step.guard is None or self._predicate_holds(
            step.guard.predicate,
            before_png,
            bundle_dir,
            params,
            workflow=workflow,
        )
        if self._governed_asset_mutation is not None:
            return False, self._governed_asset_mutation, before_png
        if not guard_holds:
            assert step.guard is not None
            if step.guard.on_unmet == "skip":
                return False, None, before_png
            return (
                False,
                (
                    f"Guard precondition for step '{step.id}' ({step.intent}) is "
                    f"unmet on the current screen "
                    f"({self._describe_predicate(step.guard.predicate)}) — "
                    "refusing to act; run aborted"
                ),
                before_png,
            )

        # wait_until (readiness). SCROLL consumes its own predicate as the stop
        # condition of its closed loop (_act_scroll), so it is skipped here.
        if step.wait_until is not None and step.action is not ActionKind.SCROLL:
            pred = step.wait_until
            deadline = time.monotonic() + pred.timeout_s
            while True:
                if self._predicate_holds(
                    pred,
                    before_png,
                    bundle_dir,
                    params,
                    workflow=workflow,
                ):
                    self._record_dry_run_preconditions(step, result)
                    return True, None, before_png
                if time.monotonic() >= deadline:
                    return (
                        False,
                        (
                            f"wait_until predicate for step '{step.id}' "
                            f"({step.intent}) did not hold within "
                            f"{pred.timeout_s:.1f}s "
                            f"({self._describe_predicate(pred)}) — readiness never "
                            "reached; refusing to proceed-anyway; run aborted"
                        ),
                        before_png,
                    )
                time.sleep(self.poll_interval_s)
                before_png = self.vision.wait_settled(self.backend)

        self._record_dry_run_preconditions(step, result)
        return True, None, before_png

    def _predicate_holds(
        self,
        pred: Predicate,
        frame_png: bytes,
        bundle_dir: Path,
        params: Mapping[str, RuntimeParamScalar],
        *,
        workflow: Optional[Workflow] = None,
    ) -> bool:
        """Evaluate a Predicate against the current frame / run params.

        Deterministic and ZERO model calls (the $0 runtime guarantee):
        ``anchor_resolves`` runs the resolution ladder with NO grounder,
        ``text_present`` / ``text_absent`` use the tolerant OCR presence check,
        ``param_equals`` is a string compare, and ``and`` / ``or`` / ``not``
        compose. An unknown kind fails safe (does not hold). An exact
        ``text_present`` uses :meth:`_exact_text_holds` (OCR, then the DOM).
        """
        kind = pred.kind.value if hasattr(pred.kind, "value") else pred.kind
        if kind == "text_present" and pred.exact:
            return bool(pred.text and self._exact_text_holds(pred.text, frame_png))
        return evaluate_program_predicate(
            pred,
            frame_png,
            runtime_params_for_gui(params),
            vision=self.vision,
            viewport=_frame_viewport(frame_png),
            asset_loader=lambda rel: self._asset_bytes(
                bundle_dir,
                rel,
                workflow=workflow,
            ),
        )

    def _field_region(
        self,
        field_point: Optional[Point],
        structural_region: Optional[Region] = None,
        *,
        masked: bool = False,
    ) -> Optional[Region]:
        """Region to observe for typed input, or None for the whole frame."""
        vw, vh = self.backend.viewport
        if structural_region is not None:
            sx, sy, sw, sh = structural_region
            x = max(0, sx - FIELD_REGION_PAD)
            y = max(0, sy - FIELD_REGION_PAD)
            right = min(vw, sx + sw + FIELD_REGION_PAD)
            bottom = min(vh, sy + sh + FIELD_REGION_PAD)
            if right > x and bottom > y:
                return (x, y, right - x, bottom - y)
        if field_point is None:
            return None
        w = min(MASKED_FIELD_REGION_WIDTH, vw) if masked else vw
        h = min(FIELD_REGION_HEIGHT, vh)
        x = min(max(0, field_point[0] - w // 2), max(0, vw - w))
        y = min(max(0, field_point[1] - h // 2), max(0, vh - h))
        return (x, y, w, h)

    def _ocr_squashed(self, png: bytes, region: Optional[Region]) -> str:
        """Squashed OCR text of a (region of a) frame."""
        lines = self.vision.ocr(png, region=region)
        return identity_mod.comparison_squash(" ".join(line.text for line in lines))

    def _readable_chars(self, png: bytes, region: Optional[Region]) -> int:
        """Confidently readable alphanumeric characters in a region.

        The masked-acceptance metric (see ``MASKED_NEW_TEXT_SLACK``):
        password dots OCR as nothing, low-confidence noise, punctuation
        runs, or — on some platform renderers — confident homogeneous
        digit runs, while a dialog adds confident words. Counting only
        alphanumeric characters of confident, non-homogeneous lines is
        also invariant to OCR merging or splitting the same text into
        different boxes between frames.
        """
        total = 0
        for line in self.vision.ocr(png, region=region):
            if getattr(line, "confidence", 1.0) < MASKED_MIN_CONFIDENCE:
                continue
            alnum = [ch for ch in line.text if ch.isalnum()]
            if not alnum:
                continue
            most_common = max(alnum.count(ch) for ch in set(alnum))
            if len(alnum) >= 4 and most_common / len(alnum) >= MASKED_REPEAT_FRACTION:
                continue  # homogeneous glyph run: masked-dot misread
            total += len(alnum)
        return total

    def _text_value_at(self, field_point: Optional[Point]) -> Optional[str]:
        """Read an exact editable value when the backend can expose one.

        ``None`` means the substrate cannot make this observation. Empty text
        is returned as ``""`` and remains distinguishable from unavailable.
        Exceptions fail closed into the visual verifier rather than escaping.
        """
        reader = getattr(
            self.backend,
            "text_value_at" if field_point is not None else "focused_text_value",
            None,
        )
        if not callable(reader):
            return None
        try:
            value = reader(*field_point) if field_point is not None else reader()
        except Exception:
            return None
        return value if isinstance(value, str) else None

    def _typing_entry_refusal(
        self,
        workflow: Workflow,
        step: Step,
        baseline_field_value: Optional[str],
        result: StepResult,
    ) -> Optional[str]:
        """Refuse a TYPE step before its first keystroke, or None.

        A text field that already holds text is refused (#2807): a recording
        keeps no pre-type value for a text field, so replay expects the empty
        field it typed into. A search box that kept its last query, or a draft
        the app restored, would turn "Jones" into "SmithJones". An option
        selection types into a control that always shows a value, so it is
        exempt. Then the locale and keyboard layout are rechecked.
        """

        if not baseline_field_value or step.selection_commit_key is not None:
            locale_refusal = self._require_locale_invariants_before_keyboard(workflow)
            if locale_refusal is not None:
                result.safety_halt = True
                result.failure_category = "safety_halt"
            return locale_refusal
        result.input_verified = False
        result.safety_halt = True
        result.failure_category = "safety_halt"
        return (
            f"Step '{step.id}' ({step.intent}): the field already holds text "
            "before typing; typing would add to it, not replace it — run halted"
        )

    def _typed_input_landed(
        self,
        text: str,
        field_point: Optional[Point],
        baseline_png: bytes,
        *,
        field_region: Optional[Region] = None,
        baseline_field_value: Optional[str] = None,
        allow_masked: bool = False,
    ) -> tuple[bool, bool]:
        """Did the just-typed ``text`` visibly land?

        Exact structural readback is authoritative when the backend exposes
        it. Otherwise the complete lowercased, whitespace-squashed value must
        match the field's new OCR text (retried at 2x resolution), including
        short values.
        Whole unchanged context lines may be excluded. Pixel-only acceptance
        is restricted to steps declared ``secret``: masked password dots may
        render no readable text. A dialog
        painting over the region or an unreadable ordinary field must never
        count as "input landed".

        Returns:
            ``(landed, changed)`` — the verdict, and whether the field
            region's pixels changed at all (the caller's retry decision:
            retyping is only safe when nothing changed).
        """
        after_png = self._settle_seeded()
        # Masked input has no readable value: keep its pixel-only change
        # evidence local, so an unrelated change elsewhere cannot confirm it.
        region = self._field_region(field_point, field_region, masked=allow_masked)
        if baseline_field_value is not None:
            expected = baseline_field_value + text
            after_at_point = (
                self._text_value_at(field_point) if field_point is not None else None
            )
            after_focused = self._text_value_at(None)

            # Focus-bound readback is the strongest confirmation. A full-page
            # cover can hide the field from hit-testing while leaving that
            # exact editable element focused, so focused readback also
            # preserves the intended safe-halt-at-the-next-action behavior.
            if after_focused == expected:
                return True, expected != baseline_field_value

            # If hit-testing can read the value but focus moved elsewhere, an
            # interstitial/dialog stole focus after delivery. That is an
            # unknown state, not a success: the value could belong to an
            # obscured/replaced control.
            if after_at_point == expected:
                return False, True

            observed = [
                value for value in (after_at_point, after_focused) if value is not None
            ]
            if observed and all(value == baseline_field_value for value in observed):
                return False, False
            if observed:
                # A partial/different value is an unknown state and must halt
                # without destructive select-all.
                return False, True
            # A structurally readable field disappearing after delivery means
            # it was covered, replaced, or navigated away. Do not downgrade to
            # OCR, which could read the intended text elsewhere on the screen.
            return False, True
        changed = self.vision.pixels_changed(baseline_png, after_png, region=region)
        # Dropdown: typing selects the option whose label matches. When the
        # focused <select> at the field point now shows exactly the typed
        # label (whitespace-squashed, case-insensitive), the input landed.
        # Any other answer falls through to the visual check, unchanged.
        if field_point is not None and not allow_masked:
            reader = getattr(self.backend, "focused_select_label_at", None)
            label: Optional[str] = None
            if callable(reader):
                try:
                    label = reader(int(field_point[0]), int(field_point[1]))
                except Exception:
                    label = None
            if (
                isinstance(label, str)
                and identity_mod.comparison_squash(text)
                and identity_mod.comparison_squash(label).casefold()
                == identity_mod.comparison_squash(text).casefold()
            ):
                return True, True
        if not changed:
            return False, False
        needle = identity_mod.comparison_squash(text)

        def exact_ocr_value(
            before: bytes, after: bytes, crop: Optional[Region]
        ) -> bool:
            after_lines = [
                (line, identity_mod.comparison_squash(line.text))
                for line in self.vision.ocr(after, region=crop)
                if identity_mod.comparison_squash(line.text)
            ]
            observed = [value for _line, value in after_lines]
            if needle and "".join(observed) == needle:
                return True
            if allow_masked or not needle:
                return False
            # The readback window may include unchanged labels beside the
            # field. Remove whole unchanged OCR lines, with multiplicity;
            # every remaining character must belong to the complete value.
            previous = Counter(
                identity_mod.comparison_squash(line.text)
                for line in self.vision.ocr(before, region=crop)
            )
            added: list[tuple[Any, str]] = []
            for line, value in after_lines:
                if previous[value]:
                    previous[value] -= 1
                else:
                    added.append((line, value))
            if "".join(value for _line, value in added) == needle:
                return True
            # On full-width readback bands, an unrelated label far from the
            # field can fluctuate by one OCR glyph between frames even though
            # its pixels never changed. Keep only lines whose own bounding box
            # actually changed pixels between ``before`` and ``after``; any
            # real overlay, dialog, or record switch changes pixels and stays
            # in ``changed_added`` so it still halts.
            changed_added: list[str] = []
            for line, value in added:
                lreg = getattr(line, "region", None)
                if lreg is None or len(lreg) != 4:
                    changed_added.append(value)
                    continue
                try:
                    if self.vision.pixels_changed(before, after, region=tuple(lreg)):
                        changed_added.append(value)
                except (OSError, ValueError, RuntimeError, TypeError):
                    changed_added.append(value)
            return "".join(changed_added) == needle

        if exact_ocr_value(baseline_png, after_png, region):
            return True, changed
        if region is not None:
            upscaled = identity_mod.upscale_crop(after_png, region)
            before_upscaled = identity_mod.upscale_crop(baseline_png, region)
            if upscaled is not None and before_upscaled is not None:
                if exact_ocr_value(before_upscaled, upscaled, None):
                    return True, changed
        # Pixels changed but the value is unreadable: masked rendering is
        # the only acceptable explanation, and masked rendering adds no
        # confidently readable alphanumeric text (dot glyphs OCR as
        # nothing, noise, or punctuation — platform-dependent). Anything
        # else (a dialog over the field, another widget's text) must fail
        # the verdict.
        if not allow_masked:
            return False, changed
        landed = (
            self._readable_chars(after_png, region)
            <= self._readable_chars(baseline_png, region) + MASKED_NEW_TEXT_SLACK
        )
        return landed, changed

    def _active_window_focus_refusal(self, step: Step) -> Optional[str]:
        """Verify the target window still holds active focus before keystrokes.

        Rank 16 guard: before retrying input after a no-change observation,
        confirm the bound window is still focused so retry keystrokes cannot
        land in a newly raised modal, popup, or background application.
        """
        for attr in (
            "verify_active_window_focus",
            "has_active_window_focus",
            "is_window_focused",
        ):
            checker = getattr(self.backend, attr, None)
            if callable(checker):
                try:
                    focused = bool(checker())
                except (OSError, RuntimeError, ValueError, AttributeError) as exc:
                    return (
                        f"Typed input retry for step '{step.id}' ({step.intent}) "
                        f"refused: active-window focus check failed ({type(exc).__name__}); "
                        "run aborted"
                    )
                if not focused:
                    return (
                        f"Typed input retry for step '{step.id}' ({step.intent}) "
                        "refused: target window no longer holds active focus before "
                        "retry keystrokes; run aborted"
                    )
                return None
        return None

    @timed_span("postcondition")
    def _verify_typed_input(
        self,
        step: Step,
        text: str,
        field_point: Optional[Point],
        baseline_png: bytes,
        result: StepResult,
        *,
        workflow: Workflow,
        params: Mapping[str, RuntimeParamScalar],
        bundle_dir: Path,
        run_dir: Path,
        resolution: Optional[Resolution],
        field_region: Optional[Region] = None,
        baseline_field_value: Optional[str] = None,
        allow_masked: bool = False,
        allow_retry: bool = True,
    ) -> Optional[str]:
        """Verify TYPE; retry input only after exact unchanged-field proof.

        Bounded read-only observations live in ``typed_echo``. A changed but
        unreadable field always halts; remaining browser/structural guards
        decide whether an unchanged field permits one refocus/retype.
        """
        landed, changed = read_typed_echo(
            lambda: self._typed_input_landed(
                text,
                field_point,
                baseline_png,
                field_region=field_region,
                baseline_field_value=baseline_field_value,
                allow_masked=allow_masked,
            )
        )
        if landed:
            result.input_verified = True
            return None
        if changed:
            result.input_verified = False
            return (
                f"Typed input could not be verified for step '{step.id}' "
                f"({step.intent}): the field region changed but the typed "
                "value is not readable there (something else rendered over "
                "or instead of the input) — retyping is unsafe in this "
                "state; run aborted"
            )
        can_retry = (
            allow_retry
            and workflow.surface in (None, "web")
            and isinstance(self.backend, StructuralBackend)
            and bool(self.backend.url)
            and baseline_field_value is not None
        )
        if not can_retry:
            result.input_verified = False
            # This is a halt, not a new delivery edge: recheck authority
            # without consuming a durable fence or an approval permit.
            refusal = self._fresh_actuation_authorization_refusal(
                workflow, params, step
            )
            if refusal is not None:
                result.safety_halt = True
                result.failure_category = (
                    "governed_refusal"
                    if self.governed_authorization is not None
                    else "safety_halt"
                )
                return refusal
            return (
                f"Typed input could not be verified for step '{step.id}' "
                f"({step.intent}): the target field showed no confirmed change; "
                "refusing an unleased refocus/retype retry after possibly stray input"
            )
        focus_refusal = self._active_window_focus_refusal(step)
        if focus_refusal is not None:
            result.input_verified = False
            result.safety_halt = True
            result.failure_category = "safety_halt"
            return focus_refusal
        result.input_retried = True
        retry_resolution = resolution
        retry_region = field_region
        retry_frame = baseline_png
        needs_revalidation = self._step_needs_consequential_revalidation(step, workflow)
        if field_point is not None:
            if needs_revalidation:
                (
                    retry_resolution,
                    retry_region,
                    retry_frame,
                    retry_error,
                ) = self._revalidate_consequential_actuation(
                    step,
                    retry_resolution,
                    retry_region,
                    retry_frame,
                    params,
                    workflow,
                    bundle_dir,
                    result,
                    run_dir=run_dir,
                )
                if retry_error is not None:
                    result.input_verified = False
                    return retry_error
                if retry_resolution is None:
                    result.input_verified = False
                    return (
                        f"Typed input retry for step '{step.id}' ({step.intent}) "
                        "could not freshly resolve its field; run aborted"
                    )
                field_point = retry_resolution.point
            refusal = self._refocus_landing_gate(
                step, retry_resolution, retry_frame, workflow, bundle_dir, result
            )
            if refusal is not None:
                result.input_verified = False
                return refusal
            refusal = self._delivery_authorization_refusal(
                workflow, params, step, result
            )
            if refusal is not None:
                result.input_verified = False
                return refusal
            self._require_qualification_environment_current()
            self._deliver_backend_call(
                result,
                lambda: self.backend.click(*field_point),
            )
            # Replace, don't append: if the first attempt DID land but was
            # not visible to the diff/OCR, retyping raw would double it.
            if needs_revalidation:
                (
                    retry_resolution,
                    retry_region,
                    retry_frame,
                    retry_error,
                ) = self._revalidate_consequential_actuation(
                    step,
                    retry_resolution,
                    retry_region,
                    retry_frame,
                    params,
                    workflow,
                    bundle_dir,
                    result,
                    run_dir=run_dir,
                    arm_keyboard=True,
                )
                if retry_error is not None:
                    result.input_verified = False
                    return retry_error
                if retry_resolution is None or retry_resolution.point != field_point:
                    self._cancel_guarded_keyboard()
                    result.input_verified = False
                    return (
                        f"Typed input retry for step '{step.id}' ({step.intent}) "
                        "resolved to a different field after refocus; run aborted"
                    )
            refusal = self._delivery_authorization_refusal(
                workflow, params, step, result
            )
            if refusal is not None:
                result.input_verified = False
                return refusal
            self._require_qualification_environment_current()
            self._deliver_backend_call(
                result,
                lambda: self.backend.press("ControlOrMeta+a"),
            )

        # The refocus click and select-all key each consume an opaque remote
        # lease.  Acquire and validate one more exact frame for the retype edge.
        if needs_revalidation:
            (
                retry_resolution,
                retry_region,
                retry_baseline,
                retry_error,
            ) = self._revalidate_consequential_actuation(
                step,
                retry_resolution,
                retry_region,
                retry_frame,
                params,
                workflow,
                bundle_dir,
                result,
                run_dir=run_dir,
                arm_keyboard=True,
            )
            if retry_error is not None:
                result.input_verified = False
                return retry_error
        else:
            retry_baseline = self.backend.screenshot()
        if (
            needs_revalidation
            and field_point is not None
            and (retry_resolution is None or retry_resolution.point != field_point)
        ):
            self._cancel_guarded_keyboard()
            result.input_verified = False
            return (
                f"Typed input retry for step '{step.id}' ({step.intent}) "
                "resolved to a different field before retyping; run aborted"
            )
        refusal = self._delivery_authorization_refusal(workflow, params, step, result)
        if refusal is not None:
            result.input_verified = False
            return refusal
        locale_refusal = self._require_locale_invariants_before_keyboard(workflow)
        if locale_refusal is not None:
            result.input_verified = False
            result.safety_halt = True
            result.failure_category = "safety_halt"
            return locale_refusal
        focus_refusal = self._active_window_focus_refusal(step)
        if focus_refusal is not None:
            result.input_verified = False
            result.safety_halt = True
            result.failure_category = "safety_halt"
            return focus_refusal
        self._require_qualification_environment_current()
        self._deliver_backend_call(result, lambda: self.backend.type_text(text))
        landed, _changed = self._typed_input_landed(
            text,
            field_point,
            retry_baseline,
            field_region=retry_region,
            # Select-all means the retry's expected exact value is ``text``
            # regardless of what the field contained before replacement.
            baseline_field_value="" if baseline_field_value is not None else None,
            allow_masked=allow_masked,
        )
        if landed:
            result.input_verified = True
            return None
        result.input_verified = False
        return (
            f"Typed input could not be verified for step '{step.id}' "
            f"({step.intent}): the screen did not change where the text "
            "should have appeared and OCR could not find the typed value, "
            "after one refocus-and-retype retry — keystrokes likely fell on "
            "a non-input target (focus lost); run aborted"
        )

    @timed_span("postcondition")
    def _verify_selected_option(
        self,
        step: Step,
        text: str,
        after_png: bytes,
        bundle_dir: Path,
        workflow: Workflow,
        result: StepResult,
    ) -> Optional[str]:
        """Require the option value on the final settled, re-resolved field.

        Unlike ordinary TYPE verification, selection never accepts pixel
        change alone and never retries: the commit key may already have changed
        the control. Structural readback must equal the intended option, or OCR
        must recover one complete exactly normalized line inside only the final
        live field region. The compiled region qualifies geometry but never
        supplies runtime coordinates. This method does not settle again: its
        caller passes the one final frame used by all post-action checks.
        """

        if _clinic_hooks.typeahead_owns_step(self, step, workflow):
            return (
                None
                if result.input_verified is True
                else f"Step '{step.id}' typeahead selection read-back did not match"
            )
        if step.choice is not None:
            confirm = getattr(self.backend, "confirm_choice", None)
            cause_type = "choice_unverified"
            try:
                result.input_verified = bool(callable(confirm) and confirm())
            except Exception as exc:
                result.input_verified = False
                cause_type = type(exc).__name__
            if result.input_verified:
                return None
            if (
                result.delivery_uncertainty is None
                and result.delivery_attempted is not False
            ):
                result.delivery_uncertainty = ActionDeliveryUncertainty(
                    operation=(
                        "choice_select"
                        if step.choice.kind == "native_select"
                        else "choice_click"
                    ),
                    native=False,
                    observed_at=datetime.now(timezone.utc).isoformat(),
                    cause_type=cause_type,
                )
            result.safety_halt = True
            result.failure_category = "safety_halt"
            return (
                f"Chosen option for step '{step.id}' no longer shows on its "
                "control after the page settled (choice_unverified); run aborted"
            )
        if step.native_selection is not None:
            result.input_verified = False
            resolution, _region, error = self._resolve_step(
                step, after_png, bundle_dir, workflow, allow_grounder=False
            )
            if (
                error is None
                and resolution is not None
                and resolution.rung == "structural"
                and isinstance(self.backend, NativeSelectBackend)
            ):
                observed = self.backend.native_selected_option_at(*resolution.point)
                contract = step.native_selection
                if (
                    isinstance(observed, dict)
                    and observed.get("value") == contract.value
                    and observed.get("label") == contract.label
                    and observed.get("options")
                    == [option.model_dump(mode="json") for option in contract.options]
                ):
                    result.input_verified = True
                    return None
            result.safety_halt = True
            result.failure_category = "governed_refusal"
            return (
                f"Native selected option for step '{step.id}' could not be verified "
                "on the same committed control; refusing continuation without retry"
            )
        qualified_readback = step.selection_region
        qualified_target = step.anchor.region if step.anchor is not None else None
        if qualified_readback is None or qualified_target is None:
            result.input_verified = False
            return f"Option selection for step '{step.id}' has no field region"
        resolution, live_region, resolve_error = self._resolve_step(
            step,
            after_png,
            bundle_dir,
            workflow,
            # Final option verification is exact retained-evidence work. A
            # model may propose a governed repair after a halt, but it cannot
            # supply the target region that certifies the committed value.
            allow_grounder=False,
        )
        if (
            resolve_error is not None
            or resolution is None
            or not self._selection_region_compatible(qualified_target, live_region)
        ):
            result.input_verified = False
            result.safety_halt = True
            result.failure_category = "governed_refusal"
            return (
                f"Selected option field could not be re-resolved with compatible "
                f"geometry on the final settled frame for step '{step.id}' "
                f"({step.intent}); the run halted"
            )
        assert live_region is not None
        live_readback = self._mapped_selection_readback_region(
            qualified_target,
            qualified_readback,
            live_region,
            after_png,
        )
        if live_readback is None:
            result.input_verified = False
            result.safety_halt = True
            result.failure_category = "governed_refusal"
            return (
                f"Selected option readback region could not be mapped onto the "
                f"final settled frame for step '{step.id}' ({step.intent}); the "
                "run halted"
            )
        exact = self._text_value_at(resolution.point)
        if exact is not None:
            verified = identity_mod.comparison_squash(
                exact
            ) == identity_mod.comparison_squash(text)
        else:
            needle = identity_mod.comparison_squash(text)
            verified = any(
                getattr(line, "confidence", 1.0) >= 0.5
                and identity_mod.comparison_squash(line.text) == needle
                for line in self.vision.ocr(after_png, region=live_readback)
            )
            if not verified:
                upscaled = identity_mod.upscale_crop(after_png, live_readback)
                if upscaled is not None:
                    verified = any(
                        getattr(line, "confidence", 1.0) >= 0.5
                        and identity_mod.comparison_squash(line.text) == needle
                        for line in self.vision.ocr(upscaled, region=None)
                    )
        result.input_verified = verified
        if verified:
            return None
        result.safety_halt = True
        result.failure_category = "governed_refusal"
        return (
            f"Selected option could not be verified for step '{step.id}' "
            f"({step.intent}) inside its exact live re-resolved field region; the "
            "commit may have selected a different value, so the run halted"
        )

    @staticmethod
    def _selection_region_compatible(
        qualified: Region,
        live: Optional[Region],
    ) -> bool:
        """Check live field shape without treating recorded coordinates as truth.

        Remote drift may translate the field, so x/y intentionally do not
        participate. A resolution rung that returns no region, flips the field
        orientation, or changes either dimension by more than 25% cannot safely
        inherit the recorded option-selection contract.
        """

        if live is None:
            return False
        _, _, qualified_w, qualified_h = qualified
        _, _, live_w, live_h = live
        if min(qualified_w, qualified_h, live_w, live_h) <= 0:
            return False
        if (qualified_w >= qualified_h) != (live_w >= live_h):
            return False
        return (
            0.75 <= live_w / qualified_w <= 1.25
            and 0.75 <= live_h / qualified_h <= 1.25
        )

    @staticmethod
    def _selection_target_continuous(
        qualified: Region,
        focused: Point,
        refreshed: Point,
    ) -> bool:
        """Require both select phases to name the same focused field.

        Reuse the selection contract's 25% size tolerance for point drift.
        This permits small OCR/template jitter but refuses a second control.
        """

        _, _, qualified_w, qualified_h = qualified
        if qualified_w <= 0 or qualified_h <= 0:
            return False
        return (
            abs(refreshed[0] - focused[0]) <= qualified_w * 0.25
            and abs(refreshed[1] - focused[1]) <= qualified_h * 0.25
        )

    def _structural_state(self) -> dict[str, Any]:
        """Structural observations the backend can provide right now.

        Backends MAY expose ``url`` / ``page_title`` / ``page_count`` (see
        ``openadapt_flow.backend.StructuralBackend``). Missing observations
        are simply absent from the dict.
        """
        state: dict[str, Any] = {}
        for key in ("url", "page_title", "page_count"):
            try:
                value = getattr(self.backend, key, None)
            except Exception:
                value = None
            if value is not None:
                state[key] = value
        return state

    def _structural_changed(
        self, key: str, start_state: dict[str, Any]
    ) -> Optional[bool]:
        """Whether structural observation ``key`` differs from step start.

        Returns None when the observation is unavailable on either side —
        the caller treats that as an honestly-unverifiable pass (a bundle
        recorded on a structural backend may replay on one that is not;
        see docs/LIMITS.md).
        """
        try:
            current = getattr(self.backend, key, None)
        except Exception:
            current = None
        start = start_state.get(key)
        if current is None or start is None:
            return None
        return current != start

    @timed_span("postcondition")
    def _check_postconditions(
        self,
        step: Step,
        frame_png: bytes,
        bundle_dir: Path,
        start_state: dict[str, Any],
        result: Optional[StepResult] = None,
        *,
        workflow: Optional[Workflow] = None,
    ) -> tuple[bool, bytes, list[str]]:
        """Poll postconditions until each passes or times out.

        Each postcondition is polled (fresh screenshots) up to its own
        ``timeout_s``. If any fails, the screen is re-settled once and all
        postconditions are re-checked a single time. If a VLM state-verifier
        is configured, a render-drift-sensitive postcondition that still failed
        gets one last drift-oracle pass (see :meth:`_drift_oracle_rescue`),
        but never on a step that can leave a business effect behind (see
        :meth:`_postcondition_confirms_a_write`). ``workflow`` lets a qualified
        operator risk decision count; without it the classification is the
        stricter step-only one.

        Returns:
            (ok, last_frame, failed) — the frame the final verdict was based
            on, plus human-readable descriptions of the postconditions that
            failed the final check (empty when ok).
        """
        self._pc_page_scale = _uniform_page_scale(step, result)
        self._pc_scaled_match = False
        effective_scale = self._effective_postcondition_scale()
        self._pc_resolved_box = self._resolved_target_box(
            step, result, page_scale=effective_scale
        )
        try:
            ok, frame_png = self._poll_postconditions(
                step, frame_png, bundle_dir, start_state
            )
            if ok:
                self._note_page_scale(result)
                return True, frame_png, []
            # One re-settle retry.
            frame_png = self.vision.wait_settled(self.backend)
            failed_pcs = [
                pc
                for pc in step.expect
                if not self._postcondition_passes(
                    pc, frame_png, bundle_dir, start_state
                )
            ]
            if not failed_pcs:
                self._note_page_scale(result)
        finally:
            self._pc_page_scale = None
            self._pc_resolved_box = None
        if (
            failed_pcs
            and self.state_verifier is not None
            and not self._postcondition_confirms_a_write(step, workflow)
        ):
            failed_pcs = self._drift_oracle_rescue(failed_pcs, frame_png, result)
        self._stamp_duplicate_check(result, failed_pcs)
        failed = [self._describe_postcondition(pc) for pc in failed_pcs]
        return not failed_pcs, frame_png, failed

    def _effective_postcondition_scale(
        self,
        *,
        page_scale: Optional[float] = None,
    ) -> Optional[float]:
        """Single scale factor shared by target bounds, preflight, and postconditions."""
        scale = (
            page_scale
            if page_scale is not None
            else getattr(self, "_pc_page_scale", None)
        )
        if scale is None:
            live_affine = self.__dict__.get("_step_live_affine")
            if live_affine is not None and abs(float(live_affine.scale) - 1.0) > 0.03:
                scale = float(live_affine.scale)
        return scale

    @staticmethod
    def _resolve_live_anchor_relative_region(
        raw_region: tuple[int, int, int, int],
        *,
        resolved_box: Optional[tuple[int, int, int, int]],
        frame_size: Optional[tuple[int, int]],
        scale: Optional[float],
    ) -> tuple[int, int, int, int]:
        """Scale relative offsets/size once and map onto ``resolved_box`` in live coords."""
        from openadapt_flow.vision.settle import resolve_postcondition_region

        if frame_size is None:
            raise ValueError(
                "layout_changed: live frame_size is required for anchor-relative postcondition"
            )
        rel_input = (
            (
                int(round(raw_region[0] * scale)),
                int(round(raw_region[1] * scale)),
                max(1, int(round(raw_region[2] * scale))),
                max(1, int(round(raw_region[3] * scale))),
            )
            if scale is not None
            else raw_region
        )
        return resolve_postcondition_region(
            rel_input,
            resolved_box=resolved_box,
            frame_size=frame_size,
            anchor_relative=True,
        )

    @staticmethod
    def _resolved_target_box(
        step: Any,
        result: Optional[StepResult],
        *,
        page_scale: Optional[float] = None,
    ) -> Optional[tuple[int, int, int, int]]:
        """Derive trustworthy live target bounds for anchor-relative postconditions.

        Preference order:
        1. Exact live structural bounds (``resolution.structural_handle.region``).
        2. Exact live visual match bounds (``resolution.visual_evidence.matched_region``).
        3. For template rungs only (``template`` / ``template_global``), derive
           from the resolved click point plus scaled anchor offset/dimensions.
        Other visual rungs (OCR, geometry, grounder) without explicit matched
        bounds return ``None`` rather than guessing an unscaled click offset.
        """
        resolution = getattr(result, "resolution", None)
        if resolution is None:
            return None
        handle = getattr(resolution, "structural_handle", None)
        handle_region = getattr(handle, "region", None) if handle is not None else None
        if handle_region is not None and len(handle_region) == 4:
            x, y, w, h = (int(round(float(v))) for v in handle_region)
            if w > 0 and h > 0:
                return (x, y, w, h)
        visual_ev = getattr(resolution, "visual_evidence", None)
        matched_region = (
            getattr(visual_ev, "matched_region", None)
            if visual_ev is not None
            else None
        )
        if matched_region is not None and len(matched_region) == 4:
            x, y, w, h = (int(round(float(v))) for v in matched_region)
            if w > 0 and h > 0:
                return (x, y, w, h)
        rung = getattr(resolution, "rung", None)
        if rung not in ("template", "template_global"):
            return None
        anchor = getattr(step, "anchor", None)
        point = getattr(resolution, "point", None)
        if anchor is None or point is None:
            return None
        anchor_region = getattr(anchor, "region", None)
        click_point = getattr(anchor, "click_point", None)
        if anchor_region is None or len(anchor_region) != 4:
            return None
        if click_point is None or len(click_point) != 2:
            return None
        scale = float(page_scale) if page_scale is not None and page_scale > 0 else 1.0
        try:
            lx, ly = float(point[0]), float(point[1])
            arx, ary, arw, arh = (float(v) for v in anchor_region)
            acx, acy = float(click_point[0]), float(click_point[1])
            box = (
                int(round(lx + (arx - acx) * scale)),
                int(round(ly + (ary - acy) * scale)),
                int(round(arw * scale)),
                int(round(arh * scale)),
            )
        except (TypeError, ValueError):
            return None
        return box if box[2] > 0 and box[3] > 0 else None

    def _note_page_scale(self, result: Optional[StepResult]) -> None:
        """Record on ``result`` the page scale a passing check needed."""

        scale = getattr(self, "_pc_page_scale", None)
        if result is not None and scale is not None and self._pc_scaled_match:
            result.postcondition_page_scale = scale

    def _drift_oracle_rescue(
        self,
        failed_pcs: list[Any],
        frame_png: bytes,
        result: Optional[StepResult],
    ) -> list[Any]:
        """Ask the VLM state-verifier about each deterministically-failed,
        render-drift-sensitive postcondition, as a hint for the reviewer.

        A model "yes" never clears a failed postcondition: every one stays
        failed, so the step halts and goes to a person. A "yes" is recorded on
        ``result.postcondition_drift_rescues`` (and printed) so the reviewer
        sees that the failure may be render drift.

        * The caller never invokes this on an irreversible or effect-bearing
          step (see :meth:`_postcondition_confirms_a_write`).
        * Only ``text_present`` and ``region_stable`` are asked about — the
          kinds a theme/scale/font re-render can legitimately break.
        * Every call is recorded on ``result`` and counted as a model call.

        Returns the postconditions that remain failed: all of ``failed_pcs``.
        """
        assert self.state_verifier is not None  # guaranteed by the caller (line ~2618)
        survivors: list[Any] = []
        for pc in failed_pcs:
            expected = self._expected_state_text(pc)
            if expected is None:  # not a drift-rescuable kind
                survivors.append(pc)
                continue
            if result is not None:
                result.drift_oracle_calls += 1
            try:
                confirmed = self.state_verifier.holds(frame_png, expected)
            except Exception:
                confirmed = False  # fail-safe: any error keeps the halt
            if confirmed and result is not None:
                result.postcondition_drift_rescues.append(
                    self._describe_postcondition(pc)
                )
            survivors.append(pc)  # a model "yes" is a hint, never a pass
        return survivors

    @staticmethod
    def _expected_state_text(pc: Any) -> Optional[str]:
        """A natural-language expected-state for the drift-oracle, or None if
        the postcondition kind is not render-drift-rescuable."""
        kind = pc.kind.value if hasattr(pc.kind, "value") else pc.kind
        if kind == "text_present" and pc.text and not pc.text_clock:
            return f"the text {pc.text!r} is visible on the screen"
        if kind == "region_stable":
            return "the content recorded in the highlighted region is present"
        return None

    def _scaled_region_match(
        self,
        frame_png: bytes,
        template_png: bytes,
        region: tuple[int, ...],
        *,
        already_live: bool = False,
    ) -> bool:
        """The recorded content, at the page scale this step's click showed.

        A whole-page zoom (browser zoom, or an app's own scale) grows every
        element and moves it away from the top-left corner by the same
        factor, so the recorded region falls outside the search window and
        its content outside the matcher's scale band. When this step's own
        click landed at the recorded point times one uniform factor
        (:func:`_uniform_page_scale`), or the step's live affine screen
        transform established a uniform scale, look for the same template at
        that factor (within one percent), at the recorded region times that
        factor. If the zoomed region overhangs the right/bottom viewport edge
        by less than half its area, match the visible in-viewport crop.
        Thresholds are the unscaled check's: a modal, a missing panel or
        another layout still fails.
        """

        scale = getattr(self, "_pc_page_scale", None)
        if scale is None:
            live_affine = self.__dict__.get("_step_live_affine")
            if live_affine is not None and abs(float(live_affine.scale) - 1.0) > 0.03:
                scale = float(live_affine.scale)
        if scale is None:
            return False
        x, y, w, h = region
        viewport = _frame_viewport(frame_png)
        vw, vh = viewport
        if already_live:
            sx0 = int(round(x))
            sy0 = int(round(y))
            sw = max(1, int(round(w)))
            sh = max(1, int(round(h)))
        else:
            sx0 = int(round(x * scale))
            sy0 = int(round(y * scale))
            sw = max(1, int(round(w * scale)))
            sh = max(1, int(round(h * scale)))
        eff_template = template_png
        eff_scaled = (sx0, sy0, sw, sh)
        if sx0 + sw > vw or sy0 + sh > vh:
            vis_x0 = max(0, sx0)
            vis_y0 = max(0, sy0)
            vis_x1 = min(vw, sx0 + sw)
            vis_y1 = min(vh, sy0 + sh)
            vis_w = vis_x1 - vis_x0
            vis_h = vis_y1 - vis_y0
            if vis_w < 16 or vis_h < 16 or (vis_w * vis_h) < 0.5 * (sw * sh):
                return False
            try:
                import io

                from PIL import Image

                with Image.open(io.BytesIO(template_png)) as timg:
                    tw0, th0 = timg.size
                    cx0 = max(0, int(round((vis_x0 - sx0) / scale)))
                    cy0 = max(0, int(round((vis_y0 - sy0) / scale)))
                    cx1 = min(tw0, int(round((vis_x1 - sx0) / scale)))
                    cy1 = min(th0, int(round((vis_y1 - sy0) / scale)))
                    if cx1 - cx0 < 12 or cy1 - cy0 < 12:
                        return False
                    buf = io.BytesIO()
                    timg.crop((cx0, cy0, cx1, cy1)).save(buf, format="PNG")
                    eff_template = buf.getvalue()
                eff_scaled = (vis_x0, vis_y0, vis_w, vis_h)
            except (OSError, ValueError):
                return False
        search = pad_region(eff_scaled, PC_TEMPLATE_SEARCH_PAD, viewport)
        matchers = [
            (self.vision.find_template, PC_TEMPLATE_THRESHOLD),
            (
                getattr(self.vision, "find_structural_template", None),
                PC_STRUCTURAL_TEMPLATE_THRESHOLD,
            ),
        ]
        for matcher, threshold in matchers:
            if not callable(matcher):
                continue
            try:
                match = matcher(
                    frame_png,
                    eff_template,
                    search_region=search,
                    scales=tuple(round(scale * f, 4) for f in _PAGE_SCALE_BAND),
                    threshold=threshold,
                )
            except TypeError:  # a vision stand-in with no scale band
                return False
            if match is not None:
                self._pc_scaled_match = True
                return True
        return False

    def _semantic_region_match(
        self,
        frame_png: bytes,
        template_png: bytes,
        region: tuple[int, ...],
        *,
        already_live: bool = False,
    ) -> bool:
        """Verify a ``region_stable`` box semantically via OCR under theme/font drift.

        When dark theme or font-size reflow prevents pixel/edge templates from
        matching, compare the text inside the recorded postcondition crop
        against the live text inside the affine-mapped region. Each recorded
        line's tokens must appear as a contiguous run of whole, exactly equal
        live tokens (never substring containment, so ``Approved`` does not
        hold for ``Unapproved`` nor ``Qty 10`` for ``Qty 100``) on one live
        line. Numbers keep their sign, currency and separators, and a number
        continuing either side of the run refuses (``Qty 10.5``, ``Qty -10``,
        ``Total ,000``). A negation or failure word the recording lacked within
        a few tokens on either side refuses (``Not yet complete``, ``Saved
        failed``, ``Approved: No``). Purely graphical crops (no readable
        recorded text) return False so synthetic or non-text stability checks
        remain strictly pixel-verified.
        """
        import re

        def _tokens(text: str) -> list[str]:
            return re.findall(_REGION_TOKEN_RE, text.casefold())

        def _numeric(tok: str) -> bool:
            return any(c.isdigit() for c in tok)

        ocr = getattr(self.vision, "ocr", None)
        if not callable(ocr):
            return False
        try:
            rec_lines = ocr(template_png, region=None)
        except (OSError, ValueError, RuntimeError):
            return False
        rec_items: list[list[str]] = []
        for line in rec_lines or ():
            toks = _tokens(str(getattr(line, "text", "") or ""))
            if sum(len(t) for t in toks) < 3:
                continue
            rec_items.append(toks)
        if not rec_items:
            return False

        live_affine = self.__dict__.get("_step_live_affine")
        if (
            not already_live
            and live_affine is not None
            and hasattr(live_affine, "map_region")
        ):
            mapped = live_affine.map_region(region)
        else:
            mapped = (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
        viewport = _frame_viewport(frame_png)
        pad_x = max(48, int(round(mapped[2] * 0.25)))
        pad_y = max(24, int(round(mapped[3] * 0.30)))
        vw, vh = viewport
        sx0 = max(0, mapped[0] - pad_x)
        sy0 = max(0, mapped[1] - pad_y)
        sx1 = min(vw, mapped[0] + mapped[2] + pad_x)
        sy1 = min(vh, mapped[1] + mapped[3] + pad_y)
        search = (sx0, sy0, max(0, sx1 - sx0), max(0, sy1 - sy0))
        if search[2] < 4 or search[3] < 4:
            return False
        try:
            live_lines = ocr(frame_png, region=search)
        except (OSError, ValueError, RuntimeError):
            return False
        live_rows = [
            _tokens(str(getattr(ln, "text", "") or "")) for ln in live_lines or ()
        ]
        if not any(live_rows):
            return False

        def _holds(rec: list[str], row: list[str], k: int) -> bool:
            n = len(rec)
            if row[k : k + n] != rec:
                return False
            before, after = row[max(0, k - _REGION_WINDOW) : k], row[k + n :]
            after = after[:_REGION_WINDOW]
            # A number continuing on either side is a changed value.
            if before and _numeric(rec[0]) and _numeric(before[-1]):
                return False
            if after and _numeric(after[0]):
                if _numeric(rec[-1]) or after[0][0] in "-+\u2212$\u20ac\u00a3\u00a5.,":
                    return False
            if before and before[-1] in _REGION_NEG_PREFIXES - set(rec):
                return False
            flips = (_REGION_NEGATIONS - _REGION_NEG_PREFIXES) | _REGION_FAILURES
            return not (set(before) | set(after)) & (flips - set(rec))

        for rec in rec_items:
            if not any(
                _holds(rec, row, k)
                for row in live_rows
                for k in range(len(row) - len(rec) + 1)
            ):
                return False
        return True

    def _dom_text_visible(self, text: str) -> bool:
        """True only when the backend proves ``text`` is visibly rendered.

        Optional backend seam ``visible_text_present`` (browser DOM). Any
        other answer, a missing seam, or an error is "not proven" -> False,
        so the caller keeps its visual check.
        """
        reader = getattr(self.backend, "visible_text_present", None)
        if not callable(reader):
            return False
        try:
            return reader(text) is True
        except Exception:
            return False

    def _postcondition_template(self, pc: Any, bundle_dir: Path) -> Optional[bytes]:
        """Bytes of a REGION_STABLE postcondition's template crop, if any."""
        rel = getattr(pc, "template", None)
        if not rel:
            return None
        workflow = self.__dict__.get("_execution_workflow_snapshot")
        return self._asset_bytes(bundle_dir, rel, workflow=workflow)

    @staticmethod
    def _prev_was_click(
        workflow: Workflow,
        step_index: int,
        graph_ctx: Optional[Any],
    ) -> bool:
        """Whether the step executed just before this TYPE step was a click."""
        if graph_ctx is not None:
            return graph_ctx.prev_action in (
                ActionKind.CLICK,
                ActionKind.DOUBLE_CLICK,
            )
        return step_index > 0 and workflow.steps[step_index - 1].action in (
            ActionKind.CLICK,
            ActionKind.DOUBLE_CLICK,
        )

    def _paginate_target(
        self,
        step: Step,
        before_png: bytes,
        bundle_dir: Path,
        workflow: Workflow,
        params: Mapping[str, RuntimeParamScalar],
        target_missed: Optional[str],
        result: StepResult,
        prior_error: Optional[str],
        run_dir: Path,
        evidence_step_id: str,
    ) -> tuple[Optional[Resolution], Optional[Region], bytes, Optional[str]]:
        """Delegate off-page target resolution to clinic_hooks pagination."""
        resolution, region, fresh_png, err = _clinic_hooks.try_paginated_resolve(
            self,
            step,
            before_png,
            bundle_dir,
            workflow,
            params,
            target_missed,
            result,
            prior_error,
        )
        if fresh_png is not before_png:
            result.before_png = self._save_step_png(
                run_dir, evidence_step_id, "before", fresh_png
            )
        return resolution, region, fresh_png, err

    @timed_span("settle")
    def _wait_starting_state_settled(
        self, before_png: bytes, step: Optional[Step] = None
    ) -> tuple[bytes, Optional[str], Optional[bool]]:
        """Readiness gate: refuse to act on a frame that never settled.

        When ``require_settled`` is on, invoke exactly ONE readiness-aware settle
        operation bounded by ``settle_readiness_timeout_s``. A screen that never
        settles (slow load, perpetual spinner), a facade that cannot report
        settledness, or an invalid/erroring settle result HALTs gracefully rather
        than acting on an arbitrary mid-transition frame.

        With the gate off (unprofiled and Demo runs), the entry frame came
        from a proceed-anyway settle. Its settledness is still recorded, and
        an irreversible step on a frame that never settled halts: a page kept
        busy by a long poll or stream must not get a save clicked on a frame
        that may still be changing (#2813).

        Returns ``(frame, None)`` when ready (or when the gate is off), else
        ``(frame, halt_reason)``.
        """
        if not self.require_settled:
            settled = getattr(self, "_last_settle_settled", None)
            self._last_settle_settled = None
            if settled is False and step is not None and step.risk == "irreversible":
                return (
                    before_png,
                    (
                        "The screen never stopped changing before the "
                        f"irreversible step '{step.id}' ({step.intent}) - "
                        "refusing to act on a frame that may still be changing; "
                        "run halted (starting state not ready)."
                    ),
                    False,
                )
            return before_png, None, settled
        fn = getattr(self.vision, "wait_settled_result", None)
        if not callable(fn):
            return (
                before_png,
                (
                    "The configured vision facade cannot report whether the screen "
                    "settled (wait_settled_result is unavailable) - refusing to "
                    "act while require_settled=True; run aborted (starting state "
                    "not ready)."
                ),
                False,
            )
        try:
            result = fn(
                self.backend,
                interval_s=self.poll_interval_s,
                timeout_s=self.settle_readiness_timeout_s,
            )
            frame = result.png
            settled = result.settled
            if not isinstance(frame, bytes) or not isinstance(settled, bool):
                raise TypeError("invalid settle result")
        except Exception as exc:
            return (
                before_png,
                (
                    "The screen readiness check failed "
                    f"({type(exc).__name__}) - refusing to act while "
                    "require_settled=True; run aborted (starting state not ready)."
                ),
                False,
            )
        if not settled:
            return (
                frame,
                (
                    "The screen never stopped changing (still loading or animating) "
                    f"within {self.settle_readiness_timeout_s:.1f}s - refusing to act "
                    "on a mid-transition frame; run aborted (starting state not "
                    "ready). If this UI animates continuously, qualify the workflow "
                    "with a bounded per-step wait_until readiness predicate over a "
                    "stable observation region before retrying; otherwise keep the "
                    "readiness gate enabled and halt."
                ),
                False,
            )
        return frame, None, True

    def _require_locale_invariants_before_keyboard(
        self, workflow: Workflow
    ) -> Optional[str]:
        """Recheck locale/layout after focus, before keystroke delivery (#1897).

        The run-start gate is not enough: a focusing click can change the
        active input layout before TYPE/KEY/HOTKEY. Re-observe the target
        facts now and refuse when they disagree with the recording or when
        a needed fact cannot be read. A workflow with no binding (pre-#1897)
        is unchecked.
        """

        if getattr(workflow, "locale_invariants", None) is None:
            return None
        from openadapt_flow.locale_invariants import (
            LocaleInvariantMismatch,
            enforce_workflow_locale_invariants,
        )

        try:
            enforce_workflow_locale_invariants(workflow)
        except LocaleInvariantMismatch as exc:
            return exc.reason
        return None

    @staticmethod
    def _postcondition_confirms_a_write(
        step: Step, workflow: Optional[Workflow]
    ) -> bool:
        """Whether ``step``'s postcondition is the screen's check on a write.

        True for any step that can leave a business effect behind: the shared
        fail-closed classifier :func:`run_gate.is_consequential` (the compiled
        ``risk`` label, the write-shaped heuristic, and any declared
        system-of-record effect), plus an unresolved risk review, which the
        transaction outcome also treats as consequential.

        On such a step the drift oracle is never asked, so a failed
        postcondition stays failed. A model "yes" is not evidence that a write
        did what was intended. The step fails exactly as it would with no
        verifier configured: the run halts unless the program declares its
        own exception handler for that state. The action was already
        delivered and nothing has proven the write absent, so
        :func:`transaction.classify_transaction_outcome` reports
        ``RECONCILIATION_REQUIRED`` for the halted run.

        On read-only and navigation steps the drift oracle is asked, but its
        "yes" is only a hint for the person who reviews the halt (see
        :meth:`_drift_oracle_rescue`): the postcondition stays failed.
        """
        if step.risk_review_required:
            return True
        return is_consequential(step, workflow)

    def _local_edit_held(self, pc: Any, start_state: dict[str, Any]) -> bool:
        """A compiler-classified local edit stayed local (fail closed).

        URL, title and page count must be observable and unchanged from the
        step's start, and focus must still be in ``pc.field_selector`` when
        one is set. Anything unobservable fails the check: the classification
        rests on this evidence (docs/design/LOCAL_EDIT_CLASSIFICATION.md).
        """

        for key in ("url", "page_title", "page_count"):
            if self._structural_changed(key, start_state) is not False:
                return False
        if pc.field_selector:
            reader = getattr(self.backend, "focused_element_matches", None)
            if not callable(reader):
                return False
            try:
                return reader(pc.field_selector) is True
            except Exception:  # noqa: BLE001 - unobservable is a failure
                return False
        return True

    def _focus_on_held(self, pc: Any) -> bool:
        """The focused element has the recorded identity, and only it does.

        Fail closed: a postcondition with no specific identity, a backend
        that can't read the focus, nothing focused, a different element, or
        a second element with the same identity all fail. With
        ``focus_active_option`` an option of the focused control must also
        be active.
        """

        from openadapt_flow.ir import focus_identity_is_specific

        if not focus_identity_is_specific(pc):
            return False
        reader = getattr(self.backend, "focus_identity", None)
        if not callable(reader):
            return False
        try:
            seen = reader()
        except Exception:  # noqa: BLE001 - unobservable is a failure
            return False
        if not isinstance(seen, dict) or seen.get("none") is not False:
            return False
        if tuple(seen.get("frame_path") or ()) != tuple(pc.focus_frame_path or ()):
            return False
        if pc.focus_by in ("testid", "id"):
            held = (
                seen.get(pc.focus_by) == pc.focus_value
                and seen.get(f"{pc.focus_by}_count") == 1
            )
            if held and pc.focus_role and pc.focus_name:
                # Recorded with a role and name too: both must still hold.
                held = (
                    seen.get("role") == pc.focus_role
                    and seen.get("name") == pc.focus_name
                )
        else:
            held = (
                seen.get("role") == pc.focus_role
                and seen.get("name") == pc.focus_name
                and seen.get("role_name_count") == 1
            )
        if held and pc.focus_active_option:
            held = seen.get("active_option") is True
        return bool(held)

    def _no_duplicate_candidate(self, pc: Any, frame_png: bytes) -> bool:
        """The duplicate check passes: no chart is, or may be, this patient.

        Records why it failed in ``self._last_duplicate_outcome`` (``exact``,
        ``close``, ``candidate`` or ``unreadable``; None when it passed), which
        the halted step's ``StepResult.duplicate_check`` carries.
        """

        outcome = self._duplicate_outcome(pc, frame_png)
        self._last_duplicate_outcome = outcome
        return outcome is None

    def _duplicate_outcome(self, pc: Any, frame_png: bytes) -> Optional[str]:
        """None when the check passes, else why it failed.

        With a record source (``runtime/checks/duplicate_record.py``): the
        decision, ``exact``, ``close`` or ``unreadable``. On the screen: the
        app's possible-duplicate list has loaded and names no candidate. A
        row is a candidate when its words include every word of this run's
        value of any ``pc.candidate_params`` parameter (case-insensitive). A
        value that is an ISO date is also compared as a date: every date the
        row shows, in any format intake reads (``Apr 20, 1944``,
        ``20.04.1944``, ``04/20/1944``), is normalized and compared, and a
        row date that reads either way counts when either reading matches.
        A listed candidate is ``candidate``. Fails closed as ``unreadable``:
        an unreadable list, a missing or empty parameter, or an empty list
        without its "no matches" marker.
        """

        params = (
            getattr(self, "_current_params", None)
            or getattr(self, "_run_params", None)
            or {}
        )
        self._last_duplicate_check = None
        pinned = getattr(pc, "candidate_source", None)
        source = (
            None
            if pinned == "screen"
            else self._duplicate_source(
                pinned == "record", getattr(pc, "candidate_channel", None)
            )
        )
        if pinned == "record" and source is None:
            # The program was qualified with the record check; without a
            # record channel it must not fall back to the screen.
            from openadapt_flow.runtime.checks.duplicate_record import (
                DuplicateCheckResult,
            )

            self._last_duplicate_check = DuplicateCheckResult(
                "unreadable",
                channel="none",
                reason="the program requires the record check and this run has "
                "no record channel",
            )
            return "unreadable"
        if source is not None:
            if self._no_duplicate_record(source, params, pc):
                return None
            checked = self._last_duplicate_check
            decision = getattr(checked, "decision", "unreadable")
            return decision if decision in ("exact", "close") else "unreadable"
        names = tuple(pc.candidate_params or ())
        if not pc.candidate_rows or not names or not pc.text:
            return "unreadable"
        reader = getattr(self.backend, "element_texts", None)
        if not callable(reader):
            return "unreadable"
        rows = reader(pc.candidate_rows, tuple(pc.candidate_frame_path or ()))
        if rows is None:
            return "unreadable"

        def words(value: str) -> list[str]:
            return re.findall(r"[0-9a-z]+", value.casefold())

        wanted = []
        wanted_dates: set[str] = set()
        for name in names:
            text = runtime_param_text(params[name]) if name in params else ""
            value = words(text)
            if not value:
                return "unreadable"
            wanted.append(value)
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text.strip()):
                wanted_dates.add(text.strip())
        if not rows:
            # Nothing listed: only the list's own "no matches" marker shows
            # the search finished.
            if self._dom_text_visible(pc.text):
                return None
            if self.vision.text_present(frame_png, pc.text):
                return None
            return "unreadable"  # the list never loaded
        for row in rows:
            row_words = set(words(row))
            if any(all(w in row_words for w in value) for value in wanted):
                return "candidate"
            if wanted_dates and wanted_dates & _row_dates(row):
                return "candidate"
        return None

    def _stamp_duplicate_check(self, result: Any, failed_pcs: Any) -> None:
        """Put the duplicate check's failure on the halted step's result."""

        if result is None or not any(
            getattr(pc.kind, "value", pc.kind) == "no_duplicate_candidate"
            for pc in failed_pcs
        ):
            return
        result.duplicate_check = (
            getattr(self, "_last_duplicate_outcome", None) or "unreadable"
        )

    def _duplicate_source(
        self, pinned_record: bool = False, channel: Any = None
    ) -> Any:
        """This run's duplicate-check record source, or None (the screen)."""

        from openadapt_flow.runtime.checks.duplicate_record import (
            resolve_duplicate_source,
        )

        return resolve_duplicate_source(
            self.effect_verifier,
            getattr(self, "_duplicate_requested", "auto"),
            pinned_record=pinned_record,
            channel=channel,
        )

    def _no_duplicate_record(
        self, source: Any, params: dict[str, Any], pc: Any = None
    ) -> bool:
        """The duplicate check with the system of record as its source.

        Proceeds only when the record channel answers completely and no chart
        is this patient (``decision == "none"``). An exact or close match, or
        an unreadable channel, fails the check, and the halt names the
        records found and why (``_describe_postcondition``).
        """

        from openadapt_flow.runtime.checks.duplicate_record import (
            RECORD_FIELDS,
            check_duplicate,
        )

        # Which run parameter fills each field: RECORD_FIELDS by default,
        # ``pc.candidate_record_fields`` for any other program.
        mapped = getattr(pc, "candidate_record_fields", None) or {}
        names = {**RECORD_FIELDS, **dict(mapped)}
        want = {
            field: runtime_param_text(params[name]) if name in params else ""
            for field, name in names.items()
        }
        try:
            result = check_duplicate(source, want)
        except Exception as exc:  # noqa: BLE001 - any failure fails closed
            from openadapt_flow.runtime.checks.duplicate_record import (
                DuplicateCheckResult,
            )

            result = DuplicateCheckResult(
                "unreadable",
                channel=getattr(source, "channel", ""),
                reason=f"the record check failed ({type(exc).__name__})",
            )
        self._last_duplicate_check = result
        return result.proceed

    def _field_value_shown(self, pc: Any) -> bool:
        """The focused field shows this run's value of ``pc.param``.

        A dropdown's selected label matches up to spacing and case; a text
        field's value must match exactly. Unobservable is a failure.
        """

        # A program run tracks its parameters per state; a linear run keeps
        # them in ``_run_params``. Without the fallback, every linear run's
        # dropdown check failed (closed) because it saw no parameters.
        params = (
            getattr(self, "_current_params", None)
            or getattr(self, "_run_params", None)
            or {}
        )
        if not pc.param or pc.param not in params:
            return False
        expected = runtime_param_text(params[pc.param])

        def read(name: str) -> Optional[str]:
            reader = getattr(self.backend, name, None)
            if not callable(reader):
                return None
            try:
                value = reader()
            except Exception:  # noqa: BLE001 - unobservable is a failure
                return None
            return value if isinstance(value, str) else None

        def squash(value: str) -> str:
            return " ".join(value.split()).casefold()

        label = read("focused_select_label")
        if label is not None:
            return squash(label) == squash(expected)
        value = read("focused_text_value")
        return value is not None and value == expected

    def _describe_postcondition(self, pc: Any) -> str:
        """Human-readable one-liner for a postcondition (for error messages)."""
        kind = pc.kind.value if hasattr(pc.kind, "value") else pc.kind
        checked = getattr(self, "_last_duplicate_check", None)
        if kind == "no_duplicate_candidate" and checked is not None:
            found = "; ".join(
                f"{c.match} record {c.record.record_id} ({c.why})"
                for c in checked.candidates
            )
            return (
                f"no_duplicate_candidate (record check via {checked.channel}: "
                f"{checked.decision}, {checked.reason}"
                + (f": {found}" if found else "")
                + ")"
            )
        if kind == "local_edit":
            return "local_edit (URL, title, page count and focus unchanged)"
        if kind == "focus_on":
            who = (
                f"{pc.focus_role} {pc.focus_name!r}"
                if pc.focus_by == "role_name"
                else f"{pc.focus_by} {pc.focus_value!r}"
            )
            option = " with an option active" if pc.focus_active_option else ""
            return f"focus_on (the focus is on {who}{option})"
        if kind == "field_value":
            return f"field_value (the focused field shows {{{pc.param}}})"
        if kind == "no_duplicate_candidate":
            names = ", ".join(pc.candidate_params or ())
            return f"no_duplicate_candidate (no listed row has this run's {names})"
        if kind in ("text_present", "text_absent"):
            exact = " (exact)" if getattr(pc, "exact", False) else ""
            shown = _clock_checks.describe(pc, self.clock)
            return f"{kind} {shown}" if shown else f"{kind}{exact} {pc.text!r}"
        if kind in ("url_changed", "title_changed", "new_tab_opened"):
            return f"{kind} (vs. the step's start state)"
        return f"{kind} region={tuple(pc.region) if pc.region else None}"

    @timed_span("postcondition")
    def _poll_postconditions(
        self,
        step: Step,
        frame_png: bytes,
        bundle_dir: Path,
        start_state: dict[str, Any],
    ) -> tuple[bool, bytes]:
        """First pass: poll each postcondition until pass or timeout."""
        for pc in step.expect:
            deadline = time.monotonic() + pc.timeout_s
            kind = pc.kind.value if hasattr(pc.kind, "value") else pc.kind
            while True:
                if self._postcondition_passes(pc, frame_png, bundle_dir, start_state):
                    break
                if time.monotonic() >= deadline:
                    return False, frame_png
                wait_for_page = getattr(self.backend, "wait_for_page_count_above", None)
                start_pages = (start_state or {}).get("page_count")
                if (
                    kind == "new_tab_opened"
                    and callable(wait_for_page)
                    and isinstance(start_pages, int)
                ):
                    # Wait on the browser's page event, not a poll.
                    wait_for_page(start_pages, deadline - time.monotonic())
                else:
                    time.sleep(self.poll_interval_s)
                frame_png = self.backend.screenshot()
        return True, frame_png

    def _postcondition_passes(
        self,
        pc: Any,
        frame_png: bytes,
        bundle_dir: Path,
        start_state: Optional[dict[str, Any]] = None,
    ) -> bool:
        """Evaluate a single postcondition against a frame."""
        kind = pc.kind.value if hasattr(pc.kind, "value") else pc.kind
        clocked = _clock_checks.clock_text_check(self, pc, kind, frame_png)
        if clocked is not None:
            return clocked
        if kind == "local_edit":
            return self._local_edit_held(pc, start_state or {})
        if kind == "focus_on":
            return self._focus_on_held(pc)
        if kind == "field_value":
            return self._field_value_shown(pc)
        if kind == "no_duplicate_candidate":
            return self._no_duplicate_candidate(pc, frame_png)
        if kind in ("url_changed", "title_changed", "new_tab_opened"):
            key = {
                "url_changed": "url",
                "title_changed": "page_title",
                "new_tab_opened": "page_count",
            }[kind]
            changed = self._structural_changed(key, start_state or {})
            if changed is None:
                # Unobservable on this backend: pass, honestly unverified
                # (docs/LIMITS.md "vacuous" caveat).
                return True
            if kind == "new_tab_opened":
                try:
                    current = getattr(self.backend, "page_count", None)
                except Exception:
                    current = None
                start = (start_state or {}).get("page_count")
                return current is not None and start is not None and current > start
            return changed
        if kind == "text_present":
            # text_present (not find_text): presence must not depend on
            # whether the OCR engine merged the target into a longer box
            # or split it across boxes — see vision.ocr.text_present.
            if pc.text is None:
                return False
            if getattr(pc, "exact", False):
                return self._exact_text_holds(pc.text, frame_png)
            # Page-structure first: the DOM can PROVE the text is rendered,
            # visible and uncovered (exact normalized substring, stricter
            # than the fuzzy OCR match). It can never prove absence, so a DOM
            # miss falls through to the OCR check, unchanged.
            if self._dom_text_visible(pc.text):
                return True
            return self.vision.text_present(frame_png, pc.text)
        if kind == "text_absent":
            return pc.text is None or not self.vision.text_present(frame_png, pc.text)
        if kind == "region_stable":
            if pc.region is None or pc.phash is None:
                return True
            raw_region = tuple(pc.region)
            is_anchor_relative = bool(getattr(pc, "anchor_relative", False))
            if is_anchor_relative:
                scale = self._effective_postcondition_scale()
                try:
                    region = self._resolve_live_anchor_relative_region(
                        raw_region,
                        resolved_box=getattr(self, "_pc_resolved_box", None),
                        frame_size=_frame_viewport(frame_png),
                        scale=scale,
                    )
                except ValueError:
                    return False
            else:
                region = raw_region
            # Template check first: real apps re-layout by a few pixels
            # between runs (auto-scrolling panes, variable banner heights),
            # which the exact-position phash cannot tolerate — accept the
            # expected content anywhere near the recorded region.
            template_png = self._postcondition_template(pc, bundle_dir)
            if template_png is not None:
                search = pad_region(
                    region, PC_TEMPLATE_SEARCH_PAD, _frame_viewport(frame_png)
                )
                match = self.vision.find_template(
                    frame_png,
                    template_png,
                    search_region=search,
                    threshold=PC_TEMPLATE_THRESHOLD,
                )
                if match is not None:
                    return True
                # A region-stability check is about the recorded structure,
                # not its light/dark palette.  Use the same sealed template
                # and localized search on edge maps before falling back to the
                # exact-position structural pHash.  This preserves the
                # postcondition: a blocking modal or changed layout still
                # fails; only the representation becomes palette-invariant.
                structural_matcher = getattr(
                    self.vision, "find_structural_template", None
                )
                if callable(structural_matcher):
                    match = structural_matcher(
                        frame_png,
                        template_png,
                        search_region=search,
                        threshold=PC_STRUCTURAL_TEMPLATE_THRESHOLD,
                    )
                    if match is not None:
                        return True
                if self._scaled_region_match(
                    frame_png, template_png, region, already_live=is_anchor_relative
                ):
                    return True
            live = self.vision.phash_png(frame_png, region=region)
            distance = self.vision.phash_distance(live, pc.phash)
            if distance <= pc.phash_tolerance:
                return True
            return (
                template_png is not None
                and _semantic_gates.has_semantic_grounder(
                    _semantic_gates.effective_grounder_for_replayer(self, bundle_dir)
                )
                and self._semantic_region_match(
                    frame_png, template_png, region, already_live=is_anchor_relative
                )
            )
        return False

    def _exact_text_holds(self, text: str, frame_png: bytes) -> bool:
        """An exact text check (``Postcondition.exact``, ``Predicate.exact``).

        OCR must read ``text`` exactly once, as a whole line or wrapped lines
        (``vision.exact_text_count``); a near miss such as "2 matches were
        found" never passes, and two copies (two result sections) do not
        either. When OCR reads it nowhere, the DOM may still prove it visibly
        rendered (an exact normalized substring of one element's text, hit
        tested). A vision without the exact counter fails closed.
        """

        counter = getattr(self.vision, "exact_text_count", None)
        if not callable(counter):
            return False
        count = counter(frame_png, text)
        if count == 1:
            return True
        return count == 0 and self._dom_text_visible(text)
