"""Non-DOM pixel-surface backend protocol and kernel executor (Canvas, RDP, Citrix).

Bridges ``openadapt_kernel`` (PortalPack, PrepareCard, ObligationLedger, and
unified DSSE ``record/run/v1`` receipts) onto pixel-only remote display
backends such as ``openadapt_flow.backends.CanvasBrowserBackend``,
``RemoteDisplayBackend``, and ``CitrixWorkspaceBackend`` using structural
typing (Protocol / duck typing) with zero dependency on ``openadapt_flow``.
"""

from __future__ import annotations

import hashlib
import inspect
import math
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    Union,
    runtime_checkable,
)
from urllib.parse import urlparse

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt_kernel.canonical import (
    DossierVariableSchema,
    canonical_equal,
    tokenize_role_label,
)
from openadapt_kernel.copilot import AutonomyStage, PortalPack, mint_receipt
from openadapt_kernel.ledger import ObligationLedger, ReadBackProof
from openadapt_kernel.oracles import token_boundary_check
from openadapt_kernel.prepare import (
    PrepareCard,
    PrepareResolution,
    RubberStampViolationError,
)
from openadapt_kernel.receipt_bridge import (
    canonical_json,
    kernel_receipt_to_dsse_record,
    private_key_to_pem,
)

NonDomActionKind = Literal["fill", "click", "press_key", "commit"]
NonDomReadbackChannel = Literal["fresh_reload", "cross_tab"]


@runtime_checkable
class PixelSurfaceBackend(Protocol):
    """Lightweight duck-typed protocol for pixel/Canvas/RDP/Citrix backends.

    Matches ``openadapt_flow.backends.CanvasBrowserBackend``,
    ``RemoteDisplayBackend``, and ``CitrixWorkspaceBackend`` directly. Backends
    exposing ``press_key(key)`` instead of ``press(key)`` are also accepted by
    :class:`NonDomKernelExecutor`.
    """

    def screenshot(self) -> bytes: ...

    def click(self, x: int, y: int, *, double: bool = False) -> None: ...

    def type_text(self, text: str) -> None: ...

    def press(self, key: str) -> None: ...


@runtime_checkable
class PixelGrounder(Protocol):
    """Duck-typed visual grounder protocol (e.g., ConstellationGrounder, ZdrVlmGrounder)."""

    def locate(
        self,
        screen_png: bytes,
        intent: str,
        ocr_text: Optional[str] = None,
    ) -> Any: ...


@dataclass(frozen=True)
class GroundedPoint:
    """Normalized coordinate returned by a pixel grounder."""

    x: int
    y: int
    confidence: float = 1.0
    bbox: Optional[Tuple[int, int, int, int]] = None


@dataclass(frozen=True)
class NonDomStep:
    """One grounded pixel-surface action in a non-DOM step plan."""

    step_id: str
    action: NonDomActionKind
    intent: str
    field_name: Optional[str] = None
    ocr_text: Optional[str] = None
    value: Optional[str] = None
    key: Optional[str] = None
    double_click: bool = False
    clear_before_type: bool = False
    clear_chord: str = "Control+a"


@dataclass(frozen=True)
class GroundedStepRecord:
    """Zero-PHI telemetry for one pixel-surface grounding and actuation step."""

    step_id: str
    action: str
    grounded: bool
    x: Optional[int] = None
    y: Optional[int] = None
    confidence: float = 0.0
    detail: str = ""


@dataclass
class NonDomExecutionResult:
    """Structured outcome of a non-DOM kernel execution."""

    outcome: str
    surface: str
    episode_id: str
    autonomy_stage: AutonomyStage
    staged_fields: Dict[str, str] = field(default_factory=dict)
    commit_executed: bool = False
    readback_verified: bool = False
    mismatched_fields: List[str] = field(default_factory=list)
    reason: str = ""
    grounded_steps: List[GroundedStepRecord] = field(default_factory=list)
    kernel_receipt: Optional[Dict[str, Any]] = None
    dsse_receipt: Optional[Dict[str, Any]] = None


def _validate_pixel_backend(backend: Any) -> None:
    for method_name in ("screenshot", "click", "type_text"):
        if not callable(getattr(backend, method_name, None)):
            raise TypeError(f"Pixel surface backend must implement callable {method_name}()")
    if not (
        callable(getattr(backend, "press_key", None)) or callable(getattr(backend, "press", None))
    ):
        raise TypeError("Pixel surface backend must implement callable press() or press_key()")


def _dispatch_press_key(backend: Any, key: str) -> None:
    press_key_fn = getattr(backend, "press_key", None)
    if callable(press_key_fn):
        press_key_fn(key)
        return
    press_fn = getattr(backend, "press", None)
    if callable(press_fn):
        press_fn(key)
        return
    raise TypeError("Pixel surface backend must implement callable press() or press_key()")


def _dispatch_click(backend: Any, x: int, y: int, *, double: bool = False) -> None:
    if double:
        backend.click(x, y, double=True)
    else:
        backend.click(x, y)


def _infer_surface_name(backend: Any, explicit_surface: Optional[str]) -> str:
    if explicit_surface is not None and explicit_surface.strip():
        return explicit_surface.strip().lower()
    cls_name = type(backend).__name__.lower()
    if "citrix" in cls_name:
        return "citrix"
    if "canvas" in cls_name:
        return "canvas"
    if "rdp" in cls_name or "remote" in cls_name:
        return "rdp"
    return "pixel"


def _extract_grounded_point(match: Any, *, min_confidence: float) -> Optional[GroundedPoint]:
    if match is None:
        return None

    x_raw: Any = None
    y_raw: Any = None
    conf_raw: Any = 1.0
    bbox: Optional[Tuple[int, int, int, int]] = None

    if isinstance(match, GroundedPoint):
        x_raw, y_raw, conf_raw, bbox = match.x, match.y, match.confidence, match.bbox
    elif isinstance(match, Mapping):
        if "point" in match and isinstance(match["point"], Mapping):
            x_raw = match["point"].get("x")
            y_raw = match["point"].get("y")
        else:
            x_raw = match.get("x")
            y_raw = match.get("y")
        conf_raw = match.get("confidence", 1.0)
    else:
        pt = getattr(match, "point", None)
        if pt is not None:
            x_raw = getattr(pt, "x", None)
            y_raw = getattr(pt, "y", None)
        else:
            x_raw = getattr(match, "x", None)
            y_raw = getattr(match, "y", None)
        conf_raw = getattr(match, "confidence", 1.0)
        reg = getattr(match, "region", None)
        if reg is not None and all(hasattr(reg, attr) for attr in ("x", "y", "w", "h")):
            bbox = (int(reg.x), int(reg.y), int(reg.w), int(reg.h))

    if x_raw is None or y_raw is None:
        return None
    if isinstance(x_raw, bool) or isinstance(y_raw, bool) or isinstance(conf_raw, bool):
        return None
    try:
        xf = float(x_raw)
        yf = float(y_raw)
        cf = float(conf_raw)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(xf) and math.isfinite(yf) and math.isfinite(cf)):
        return None
    if xf < 0.0 or yf < 0.0 or cf < min_confidence:
        return None
    return GroundedPoint(x=int(round(xf)), y=int(round(yf)), confidence=cf, bbox=bbox)


def _invoke_ocr_oracle(ocr_oracle: Any, png_bytes: bytes) -> Union[str, Mapping[str, str]]:
    if callable(ocr_oracle):
        return ocr_oracle(png_bytes)
    read_text = getattr(ocr_oracle, "read_text", None)
    if callable(read_text):
        return read_text(png_bytes)
    extract_text = getattr(ocr_oracle, "extract_text", None)
    if callable(extract_text):
        return extract_text(png_bytes)
    raise TypeError(
        "ocr_oracle must be callable(png_bytes) or implement read_text(png_bytes) / extract_text(png_bytes)"
    )


def _verify_ocr_readback(
    expected_fields: Mapping[str, str],
    observed: Union[str, Mapping[str, str]],
) -> Tuple[bool, List[str], List[str]]:
    """Compare expected field values against OCR read-back output.

    Returns ``(verified, cited_values, missing_or_mismatched_keys)``.
    """
    non_empty_expected = {
        str(k): str(v).strip() for k, v in expected_fields.items() if str(v).strip()
    }
    if not non_empty_expected:
        return False, [], []

    if isinstance(observed, Mapping):
        norm_obs = {str(k).strip().lower(): str(v).strip() for k, v in observed.items()}
        cited: List[str] = []
        missing: List[str] = []
        for key, expected_val in non_empty_expected.items():
            obs_val = norm_obs.get(key.strip().lower(), "")
            if obs_val and canonical_equal(expected_val, obs_val, "casefold_ws"):
                cited.append(expected_val)
            else:
                missing.append(key)
        return (len(missing) == 0 and len(cited) > 0), cited, missing

    text = str(observed or "").strip()
    if not text:
        return False, [], list(non_empty_expected.keys())

    cited_vals, missing_keys = token_boundary_check(non_empty_expected, text)
    return (len(missing_keys) == 0 and len(cited_vals) > 0), cited_vals, missing_keys


def _pack_digest(pack: PortalPack) -> str:
    return hashlib.sha256(
        canonical_json(
            {
                "pack_id": pack.pack_id,
                "portal_origin": pack.portal_origin,
                "variable_fields": list(pack.variable_fields),
                "static_defaults": dict(pack.static_defaults),
                "provenance_map": dict(pack.provenance_map),
                "readback_url_pattern": pack.readback_url_pattern,
            }
        ).encode("utf-8")
    ).hexdigest()


def _origin_host(origin: str) -> str:
    raw = str(origin or "").strip()
    if not raw:
        return "pixel-surface"
    parsed = urlparse(raw)
    if parsed.hostname:
        return parsed.hostname.lower()
    return raw


def _compute_pack_bindings(pack: PortalPack, dossier: Mapping[str, str]) -> Dict[str, str]:
    bindings: Dict[str, str] = {str(k): str(v) for k, v in pack.static_defaults.items()}
    for target_field, source_key in pack.provenance_map.items():
        if source_key in dossier:
            bindings[target_field] = str(dossier[source_key])
    for fname in pack.variable_fields:
        if fname not in bindings and fname in dossier:
            bindings[fname] = str(dossier[fname])
    return bindings


def _default_steps_from_pack(
    bindings: Mapping[str, str],
    *,
    commit_intent: Optional[str] = None,
    commit_ocr_text: Optional[str] = None,
) -> List[NonDomStep]:
    steps: List[NonDomStep] = []
    for idx, (fname, val) in enumerate(bindings.items()):
        steps.append(
            NonDomStep(
                step_id=f"stage_{idx}_{fname}",
                action="fill",
                intent=f"Fill field {fname}",
                field_name=fname,
                ocr_text=fname,
                value=val,
            )
        )
    if commit_intent:
        steps.append(
            NonDomStep(
                step_id="commit_submit",
                action="commit",
                intent=commit_intent,
                ocr_text=commit_ocr_text or commit_intent,
            )
        )
    return steps


_STAGE_RANK: Dict[str, int] = {"SHADOW": 0, "DRAFT_TO_COMMIT": 1, "VERIFIED_AUTOPILOT": 2}


def _lower_stage(pack_stage: Any, override: Optional[Any]) -> AutonomyStage:
    """Return the lower of the pack's stage and an optional override.

    Unknown stage strings rank below SHADOW, so they resolve to SHADOW.
    """
    candidates = [pack_stage] if override is None else [pack_stage, override]
    ranks = [_STAGE_RANK.get(str(c), -1) for c in candidates]
    lowest = min(ranks)
    if lowest < 0:
        return "SHADOW"
    return candidates[ranks.index(lowest)]  # type: ignore[no-any-return]


class NonDomKernelExecutor:
    """Drives a PortalPack / PrepareCard plan on a pixel-only backend with OCR read-back.

    Safety defaults:
      - ``DRAFT_TO_COMMIT`` safe by default (``allow_commit=False``). Even when
        ``allow_commit=True``, commit executes only when the effective autonomy
        stage is ``VERIFIED_AUTOPILOT`` and every staged field passed grounding
        and read-back.
      - Halts immediately with zero further clicks when the visual grounder
        abstains or scores below ``min_confidence``.
      - Refuses to emit a ``VERIFIED`` receipt when post-commit OCR read-back
        is empty or disagrees on any expected field.
      - Emits unified Ed25519 DSSE ``record/run/v1`` receipts via
        :func:`openadapt_kernel.receipt_bridge.kernel_receipt_to_dsse_record`.
    """

    def __init__(
        self,
        backend: Any,
        grounder: PixelGrounder,
        ocr_oracle: Any,
        *,
        surface: Optional[str] = None,
        min_confidence: float = 0.45,
        private_key: Optional[Union[Ed25519PrivateKey, bytes]] = None,
        key_id: Optional[str] = None,
    ) -> None:
        _validate_pixel_backend(backend)
        if not callable(getattr(grounder, "locate", None)):
            raise TypeError(
                "grounder must implement callable locate(screen_png, intent, ocr_text=...)"
            )
        if not (
            callable(ocr_oracle)
            or callable(getattr(ocr_oracle, "read_text", None))
            or callable(getattr(ocr_oracle, "extract_text", None))
        ):
            raise TypeError("ocr_oracle must be callable or implement read_text() / extract_text()")
        self.backend = backend
        self.grounder = grounder
        self.ocr_oracle = ocr_oracle
        self.surface = _infer_surface_name(backend, surface)
        self.min_confidence = float(min_confidence)
        self._private_key = private_key
        self._key_id = key_id

    def _emit_receipts(
        self,
        *,
        ledger: ObligationLedger,
        pack: PortalPack,
        signing_key: Optional[Union[Ed25519PrivateKey, bytes]],
        key_id: Optional[str],
        outcome_override: Optional[str],
        model_calls: int,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        if signing_key is None:
            return None, None
        priv_pem = private_key_to_pem(signing_key)
        k_receipt = mint_receipt(
            ledger,
            pack.pack_id,
            priv_pem,
            allow_escalation_receipt=True,
            include_plaintext_values=False,
            outcome_override=outcome_override,
        )
        dsse_env = kernel_receipt_to_dsse_record(
            k_receipt,
            signing_key,
            key_id=key_id,
            surface=self.surface,
            pack_digest=_pack_digest(pack),
            model_calls=model_calls,
        )
        return k_receipt, dsse_env

    def execute(
        self,
        pack: PortalPack,
        dossier: Mapping[str, str],
        *,
        steps: Optional[Sequence[NonDomStep]] = None,
        prepare_card: Optional[PrepareCard] = None,
        prepare_resolution: Optional[PrepareResolution] = None,
        variable_schemas: Optional[
            Union[
                Sequence[DossierVariableSchema],
                Mapping[str, Union[DossierVariableSchema, Mapping[str, Any]]],
            ]
        ] = None,
        autonomy_stage: Optional[AutonomyStage] = None,
        allow_commit: bool = False,
        commit_intent: Optional[str] = None,
        commit_ocr_text: Optional[str] = None,
        expected_fields: Optional[Mapping[str, str]] = None,
        verify_staged_fields: bool = True,
        readback_channel: NonDomReadbackChannel = "fresh_reload",
        post_commit_refresh: Optional[Callable[[], None]] = None,
        external_ref: Optional[str] = None,
        private_key: Optional[Union[Ed25519PrivateKey, bytes]] = None,
        key_id: Optional[str] = None,
        episode_id: Optional[str] = None,
    ) -> NonDomExecutionResult:
        """Execute a PortalPack or PrepareCard step plan on the configured pixel backend."""
        # The override may lower the pack's stage, never raise it.
        effective_stage: AutonomyStage = _lower_stage(pack.stage, autonomy_stage)
        signing_key = private_key if private_key is not None else self._private_key
        resolved_key_id = key_id if key_id is not None else self._key_id

        ledger = ObligationLedger(episode_id=episode_id)
        ep_id = ledger.episode_id
        ledger.add_obligation(
            "primary_commit",
            f"Execute {pack.pack_id} on {self.surface}",
            target_system=pack.portal_origin,
        )
        for k, v in dossier.items():
            ledger.record_ssa_literal(str(k), str(v), source_window="dossier", turn=0)

        model_calls = 0
        grounded_steps: List[GroundedStepRecord] = []
        staged_fields: Dict[str, str] = {}

        def _halt(
            outcome: str,
            reason: str,
            *,
            commit_executed: bool = False,
            mismatched: Sequence[str] = (),
        ) -> NonDomExecutionResult:
            if outcome in ("HALTED", "ESCALATED", "FAILED"):
                ledger.finalize("error", error_detail=reason)
            k_rec, d_rec = self._emit_receipts(
                ledger=ledger,
                pack=pack,
                signing_key=signing_key,
                key_id=resolved_key_id,
                outcome_override=outcome,
                model_calls=model_calls,
            )
            return NonDomExecutionResult(
                outcome=outcome,
                surface=self.surface,
                episode_id=ep_id,
                autonomy_stage=effective_stage,
                staged_fields=dict(staged_fields),
                commit_executed=commit_executed,
                readback_verified=False,
                mismatched_fields=list(mismatched),
                reason=reason,
                grounded_steps=list(grounded_steps),
                kernel_receipt=k_rec,
                dsse_receipt=d_rec,
            )

        bindings = _compute_pack_bindings(pack, dossier)

        # 1. Anti-rubber-stamping PrepareCard gate (zero actuation while unresolved)
        if prepare_card is not None:
            if prepare_card.unresolved_slots:
                if prepare_resolution is None:
                    return _halt("PREPARE_REQUIRED", "unresolved_prepare_slots")
                schemas = (
                    variable_schemas
                    if variable_schemas is not None
                    else {
                        str(k): DossierVariableSchema(
                            var_name=str(k),
                            field_type="casefold_ws",
                            role_tokens=tokenize_role_label(str(k)),
                        )
                        for k in dossier
                    }
                )
                try:
                    resolved_slots = prepare_card.validate_resolution(prepare_resolution, schemas)
                except RubberStampViolationError:
                    return _halt("PREPARE_REQUIRED", "rubber_stamp_rejected")
            else:
                resolved_slots = dict(prepare_card.staged_bindings)

            for cidx, bound_ref in resolved_slots.items():
                label = prepare_card.control_labels.get(cidx, f"slot_{cidx}")
                var_key = bound_ref.lstrip("$")
                if var_key in dossier:
                    bindings[label] = str(dossier[var_key])
                else:
                    bindings[label] = str(bound_ref)

        step_plan = (
            list(steps)
            if steps is not None
            else _default_steps_from_pack(
                bindings,
                commit_intent=commit_intent,
                commit_ocr_text=commit_ocr_text,
            )
        )
        non_commit_steps = [s for s in step_plan if s.action != "commit"]
        commit_steps = [s for s in step_plan if s.action == "commit"]

        # 2. Ground and actuate non-commit staging steps
        for step in non_commit_steps:
            if step.action == "press_key":
                key_name = str(step.key or "")
                if not key_name:
                    return _halt("HALTED", "empty_key_step")
                _dispatch_press_key(self.backend, key_name)
                grounded_steps.append(
                    GroundedStepRecord(
                        step_id=step.step_id,
                        action=step.action,
                        grounded=True,
                        confidence=1.0,
                        detail="press_key_ok",
                    )
                )
                continue

            frame = self.backend.screenshot()
            match = self.grounder.locate(frame, step.intent, step.ocr_text)
            model_calls += 1
            point = _extract_grounded_point(match, min_confidence=self.min_confidence)
            if point is None:
                grounded_steps.append(
                    GroundedStepRecord(
                        step_id=step.step_id,
                        action=step.action,
                        grounded=False,
                        detail="grounding_abstained",
                    )
                )
                return _halt("HALTED", f"grounding_abstained:{step.step_id}")

            _dispatch_click(self.backend, point.x, point.y, double=step.double_click)
            if step.action == "fill":
                fname = step.field_name or step.step_id
                val = str(step.value) if step.value is not None else str(bindings.get(fname, ""))
                if step.clear_before_type:
                    _dispatch_press_key(self.backend, step.clear_chord)
                    _dispatch_press_key(self.backend, "Backspace")
                self.backend.type_text(val)
                staged_fields[fname] = val

            grounded_steps.append(
                GroundedStepRecord(
                    step_id=step.step_id,
                    action=step.action,
                    grounded=True,
                    x=point.x,
                    y=point.y,
                    confidence=point.confidence,
                    detail="actuated",
                )
            )

        # 3. Verify staged fields via OCR before reaching the commit boundary
        if verify_staged_fields and staged_fields:
            staged_frame = self.backend.screenshot()
            staged_obs = _invoke_ocr_oracle(self.ocr_oracle, staged_frame)
            staged_ok, _, staged_missing = _verify_ocr_readback(staged_fields, staged_obs)
            if not staged_ok:
                return _halt(
                    "HALTED",
                    "staged_readback_mismatch",
                    mismatched=staged_missing,
                )

        # 4. DRAFT_TO_COMMIT safe boundary (default)
        if not allow_commit or effective_stage != "VERIFIED_AUTOPILOT" or not commit_steps:
            return _halt(
                "READY_FOR_HUMAN_COMMIT",
                "draft_to_commit_awaiting_operator",
            )

        # 5. Ground and execute commit step(s)
        for cstep in commit_steps:
            pre_commit_frame = self.backend.screenshot()
            cmatch = self.grounder.locate(pre_commit_frame, cstep.intent, cstep.ocr_text)
            model_calls += 1
            cpoint = _extract_grounded_point(cmatch, min_confidence=self.min_confidence)
            if cpoint is None:
                grounded_steps.append(
                    GroundedStepRecord(
                        step_id=cstep.step_id,
                        action=cstep.action,
                        grounded=False,
                        detail="commit_grounding_abstained",
                    )
                )
                return _halt("HALTED", f"commit_grounding_abstained:{cstep.step_id}")

            _dispatch_click(self.backend, cpoint.x, cpoint.y, double=cstep.double_click)
            grounded_steps.append(
                GroundedStepRecord(
                    step_id=cstep.step_id,
                    action=cstep.action,
                    grounded=True,
                    x=cpoint.x,
                    y=cpoint.y,
                    confidence=cpoint.confidence,
                    detail="commit_clicked",
                )
            )

        # 6. Post-commit independent OCR read-back verification. The proof
        # names a reload channel (``fresh_reload``, ``cross_tab``), which the
        # receipt bridge grades as a level 3 read, so it may only be claimed
        # when a reload ran. Without one, OCR reads the editor the commit left
        # on screen, which can show values that never persisted: hand it to a
        # person instead of signing VERIFIED.
        if post_commit_refresh is None:
            return _halt(
                "ESCALATED",
                "readback_without_reload",
                commit_executed=True,
            )
        refreshed = post_commit_refresh()
        if refreshed is not None:
            # A synchronous refresh hook must complete inline and return None.
            # Unawaited coroutines, async generators, generators, or other
            # unconsumed return values cannot prove that the screen reloaded.
            if inspect.isawaitable(refreshed) or inspect.isgenerator(refreshed):
                close = getattr(refreshed, "close", None)
                if callable(close):
                    try:
                        close()
                    except BaseException:
                        pass
            return _halt(
                "ESCALATED",
                "readback_without_reload",
                commit_executed=True,
            )

        expected_check = (
            dict(expected_fields)
            if expected_fields is not None
            else (
                {k: bindings[k] for k in pack.variable_fields if k in bindings}
                or dict(staged_fields)
            )
        )
        if not expected_check:
            return _halt(
                "HALTED",
                "no_expected_fields_to_verify",
                commit_executed=True,
            )

        post_frame = self.backend.screenshot()
        post_obs = _invoke_ocr_oracle(self.ocr_oracle, post_frame)
        readback_ok, cited_values, missing_fields = _verify_ocr_readback(expected_check, post_obs)
        if not readback_ok:
            return _halt(
                "ESCALATED",
                "post_commit_readback_mismatch",
                commit_executed=True,
                mismatched=missing_fields,
            )

        proof = ReadBackProof(
            channel=readback_channel,
            url_or_locator=f"{self.surface}://{_origin_host(pack.portal_origin)}",
            cited_substrings=cited_values,
            external_ref=external_ref,
        )
        ledger.mark_committed("primary_commit", proof)
        decision = ledger.finalize("done")
        k_receipt, dsse_receipt = self._emit_receipts(
            ledger=ledger,
            pack=pack,
            signing_key=signing_key,
            key_id=resolved_key_id,
            outcome_override=decision.outcome,
            model_calls=model_calls,
        )
        return NonDomExecutionResult(
            outcome=decision.outcome,
            surface=self.surface,
            episode_id=ep_id,
            autonomy_stage=effective_stage,
            staged_fields=dict(staged_fields),
            commit_executed=True,
            readback_verified=True,
            mismatched_fields=[],
            reason=decision.reason,
            grounded_steps=list(grounded_steps),
            kernel_receipt=k_receipt,
            dsse_receipt=dsse_receipt,
        )


__all__ = [
    "GroundedPoint",
    "GroundedStepRecord",
    "NonDomActionKind",
    "NonDomExecutionResult",
    "NonDomKernelExecutor",
    "NonDomReadbackChannel",
    "NonDomStep",
    "PixelGrounder",
    "PixelSurfaceBackend",
]
