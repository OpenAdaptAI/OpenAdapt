"""Composable clinical runtime hooks wiring clinical_modals, pagination, and typeahead.

Keeps ``openadapt_flow.runtime.replayer`` concise by encapsulating the runtime
integration for:
- Clinical safety modal inspection (allergy, drug interaction, duplicate order,
  wrong patient alerts always halt and never auto-dismiss).
- Paginated table / worklist traversal with cycle detection and page bounds.
- Async typeahead disambiguation and read-back confirmation.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Mapping,
    Optional,
    Sequence,
    Union,
)

from openadapt_flow.backend import RemoteActuationBackend
from openadapt_flow.clinical_modals import (
    ModalCategory,
    ModalClassification,
    ModalDisposition,
    ModalPolicyPack,
    ModalRule,
    ModalSnapshot,
    default_clinical_modal_policy_pack,
)
from openadapt_flow.ir import ActionKind, Region, Resolution, Step, StepResult, Workflow
from openadapt_flow.pagination import (
    PageSnapshot,
    PaginationResult,
    PaginationStatus,
    paginate_until_eof,
)
from openadapt_flow.runtime import extract_step
from openadapt_flow.runtime import identity as identity_mod
from openadapt_flow.typeahead import (
    DisambiguationResult,
    DisambiguationStatus,
    TypeAheadCandidate,
    disambiguate_async,
    disambiguate_candidates,
)

if TYPE_CHECKING:
    from openadapt_flow.runtime.authorization import RuntimeParamScalar

__all__ = [
    "MAX_MODAL_DISMISSALS",
    "ClinicHooksConfig",
    "ClinicalModalCheckResult",
    "PaginatedTargetResolution",
    "PaginationHookConfig",
    "TypeAheadHookConfig",
    "TypeAheadSelectionResult",
    "act_clinic_step",
    "check_clinical_modal_on_frame",
    "failed_screen_error",
    "handles_step_action",
    "resolve_paginated_target",
    "run_clinical_modal_guard",
    "runtime_clinical_modal_policy_pack",
    "select_typeahead_value",
    "try_paginated_resolve",
    "typeahead_contract_error",
    "typeahead_owns_step",
]

_KNOWN_BENIGN_BUTTON_LABELS: tuple[str, ...] = (
    "Stay Signed In",
    "Continue Session",
    "Extend Session",
    "Keep Alive",
    "Dismiss",
    "Continue",
    "Resume",
    "Confirm",
    "Proceed",
    "Cancel",
    "Override",
    "Log Out",
    "Leave",
    "Stay",
    "Yes",
    "OK",
)

#: Stems of clinical and safety vocabulary. A structured modal whose title,
#: body or buttons contain any of them is never auto-dismissed, whatever the
#: policy pack classified it as (an allergy alert worded outside the pack's
#: term list must not ride along with a session-timeout classification).
_CLINICAL_VOCABULARY_STEMS: tuple[str, ...] = (
    "allerg",
    "anaphyla",
    "reaction",
    "interaction",
    "contraindicat",
    "duplicate",
    "patient",
    "medication",
    "medicine",
    "drug",
    "dose",
    "dosage",
    "prescri",
    "order",
    "chart",
    "critical",
    "lab result",
    "safety",
    "warning",
    "alert",
    "adverse",
    "override",
    "unsaved",
    "discard",
    "delete",
    "mismatch",
)

#: Bound on benign-modal dismissals before a step: after each dismissal the
#: guard re-observes, so a second dialog stacked behind the first is
#: classified before the action; still a modal after this many is refused.
MAX_MODAL_DISMISSALS = 3

#: Failures of an observation seam (OCR, modal reader, candidate list) that
#: mean "could not observe": the caller refuses. Anything else propagates and
#: fails the step.
_OBSERVATION_ERRORS: tuple[type[BaseException], ...] = (
    ImportError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    AttributeError,
    LookupError,
    TimeoutError,
)

_UNKNOWN_MODAL_CUES: tuple[str, ...] = (
    "unexpected error",
    "error code",
    "modal dialog",
    "warning:",
    "alert:",
    "system notice",
)


@dataclass(frozen=True)
class ClinicalModalCheckResult:
    """Outcome of inspecting a frame or modal snapshot for clinical/VDI dialogs."""

    modal_detected: bool
    should_halt: bool
    can_dismiss: bool
    dismiss_button: Optional[str]
    classification: Optional[ModalClassification]
    reason: str


@dataclass(frozen=True)
class PaginationHookConfig:
    """Per-step or default pagination configuration for Replayer."""

    key_fields: tuple[str, ...] = ("id",)
    max_pages: int = 20
    target_match: Optional[Mapping[str, Any]] = None
    target_text: Optional[str] = None
    target_param: Optional[str] = None
    fetch_page: Optional[Callable[[int], Optional[PageSnapshot]]] = None
    read_page: Optional[Callable[[], Optional[PageSnapshot]]] = None
    advance_page: Optional[Callable[..., bool]] = None


@dataclass(frozen=True)
class PaginatedTargetResolution:
    """Outcome of traversing a paginated table or worklist."""

    found: bool
    status: PaginationStatus
    matched_row: Optional[dict[str, Any]]
    page_index: Optional[int]
    pagination: PaginationResult
    reason: Optional[str] = None


@dataclass(frozen=True)
class TypeAheadHookConfig:
    """Per-step typeahead disambiguation and read-back configuration."""

    primary_key: str = "name"
    secondary_keys: Mapping[str, Any] = field(default_factory=dict)
    query_value: Optional[str] = None
    expected_readback: Optional[str] = None
    timeout_s: float = 2.0
    poll_interval_s: float = 0.05
    settle_polls: int = 2
    fetch_candidates: Optional[
        Callable[
            [],
            Sequence[TypeAheadCandidate] | Awaitable[Sequence[TypeAheadCandidate]],
        ]
    ] = None
    select_candidate: Optional[Callable[[TypeAheadCandidate], None]] = None
    read_value: Optional[Callable[[], Optional[str]]] = None
    #: Structured read of the committed selection's identifying fields
    #: (e.g. DOB, MRN). Required whenever ``secondary_keys`` names anything
    #: beyond ``label``; falls back to ``backend.read_typeahead_selection``.
    read_selected_fields: Optional[Callable[[], Optional[Mapping[str, Any]]]] = None


@dataclass(frozen=True)
class TypeAheadSelectionResult:
    """Outcome of typing a query, selecting a canonical option, and reading back."""

    ok: bool
    status: DisambiguationStatus
    selected: Optional[TypeAheadCandidate]
    readback_value: Optional[str]
    readback_matched: bool
    disambiguation: DisambiguationResult
    reason: str
    identity_verified: bool = False


@dataclass(frozen=True)
class ClinicHooksConfig:
    """Check alerts by default. Synthetic fixtures can explicitly turn the check off."""

    clinical_modal_policy: Optional[ModalPolicyPack] = None
    check_clinical_modals: bool = True
    synthetic_fixture: bool = False
    allow_dismiss_benign_modals: bool = False
    modal_reader: Optional[
        Callable[[bytes], Union[str, bytes, ModalSnapshot, Mapping[str, Any], None]]
    ] = None
    dismiss_modal_button: Optional[Callable[[str], None]] = None
    #: Pagination runs only on the step ids named here (after the target
    #: retry ladder misses), never on other steps.
    pagination_by_step: Mapping[str, PaginationHookConfig] = field(default_factory=dict)
    typeahead_by_step: Mapping[str, TypeAheadHookConfig] = field(default_factory=dict)


def _norm_text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split()).strip().casefold()


def runtime_clinical_modal_policy_pack() -> ModalPolicyPack:
    """Return the runtime clinical modal pack with highest-priority safety halts.

    These terms are matched against the text of the whole screen, so each must
    name an alert. A field label such as "Allergy: None" is on ordinary record
    headers and must not stop a run. An open dialog that only says
    "Allergy: ..." still halts as an unclassified dialog.
    """
    base = default_clinical_modal_policy_pack()
    clinical_safety_rule = ModalRule(
        rule_id="clinical.safety_halt_priority",
        category=ModalCategory.DRUG_ALLERGY_WARNING,
        disposition=ModalDisposition.HALT_FOR_HUMAN,
        priority=5,
        any_text_terms=(
            "allergy alert",
            "allergy warning",
            "drug-allergy",
            "drug allergy",
            "severe allergy",
            "penicillin allergy",
            "drug interaction",
            "duplicate order",
            "duplicate therapy",
            "wrong patient",
            "wrong-patient",
            "allergy-alert",
            "allergy detected",
            "critical alert",
            "critical-alert",
            "patient mismatch",
            "chart mismatch",
            "contraindication",
            "adverse reaction",
            "high alert medication",
            "dose range warning",
        ),
        description=(
            "clinical safety alert (allergy, interaction, duplicate order, or "
            "wrong patient) requires clinician review and is never auto-dismissed"
        ),
    )
    return ModalPolicyPack(
        rules=(clinical_safety_rule, *base.rules),
        name="clinical-vdi-runtime-v1",
    )


def _infer_buttons_from_text(text: str) -> tuple[str, ...]:
    low = _norm_text(text)
    found: list[str] = []
    for label in _KNOWN_BENIGN_BUTTON_LABELS:
        if _norm_text(label) in low:
            found.append(label)
    return tuple(found)


def _ocr_png_bytes(
    png_bytes: bytes,
    ocr_fn: Optional[Callable[[bytes], Any]],
) -> Optional[str]:
    """OCR ``png_bytes``; ``None`` when the frame could not be observed.

    A missing vision extra, a non-callable OCR function, an OCR exception
    and an empty result are all "could not observe", never "no modal".
    """
    fn = ocr_fn
    if fn is None:
        try:
            from openadapt_flow.vision.ocr import ocr as default_ocr

            fn = default_ocr
        except (ImportError, ModuleNotFoundError):
            return None
    if not callable(fn):
        return None
    try:
        raw = fn(png_bytes)
    except _OBSERVATION_ERRORS:  # any OCR failure means unobserved
        return None
    text: str
    if isinstance(raw, str):
        text = raw
    elif isinstance(raw, Sequence):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif hasattr(item, "text"):
                parts.append(str(getattr(item, "text")))
            elif isinstance(item, Mapping) and "text" in item:
                parts.append(str(item["text"]))
        text = " ".join(p for p in parts if p.strip())
    else:
        text = str(raw) if raw is not None else ""
    return text if text.strip() else None


def _has_clinical_vocabulary(snapshot: ModalSnapshot) -> Optional[str]:
    low = _norm_text(f"{snapshot.title} {snapshot.body} {' '.join(snapshot.buttons)}")
    for stem in _CLINICAL_VOCABULARY_STEMS:
        if stem in low:
            return stem
    return None


def _unobserved_result(reason: str) -> ClinicalModalCheckResult:
    return ClinicalModalCheckResult(
        modal_detected=False,
        should_halt=True,
        can_dismiss=False,
        dismiss_button=None,
        classification=None,
        reason=reason,
    )


def check_clinical_modal_on_frame(
    frame_text_or_png: Union[str, bytes, ModalSnapshot, Mapping[str, Any]],
    *,
    allow_dismiss_benign: bool = False,
    policy_pack: Optional[ModalPolicyPack] = None,
    buttons: Sequence[str] = (),
    title: str = "",
    ocr_fn: Optional[Callable[[bytes], Any]] = None,
) -> ClinicalModalCheckResult:
    """Inspect a frame or modal snapshot using ``clinical_modals.py``.

    Clinical safety alerts (allergy, drug interaction, duplicate order, wrong
    patient, unsaved changes, and unknown dialogs) always set ``should_halt=True``
    and ``can_dismiss=False``, even when ``allow_dismiss_benign=True``.

    Only a structured modal snapshot (a :class:`ModalSnapshot`, or a mapping
    with an explicit ``buttons`` list) can ever be dismissed, and only when no
    clinical or safety vocabulary appears anywhere in it. Full-frame text or
    OCR can halt or report no modal, never dismiss: it cannot tell which
    dialog a button belongs to. A frame whose OCR is unavailable or empty
    halts (the guard could not observe it).
    """
    pack = runtime_clinical_modal_policy_pack()
    explicit_modal = False
    structured = False

    if isinstance(frame_text_or_png, ModalSnapshot):
        snapshot = frame_text_or_png
        explicit_modal = True
        structured = True
    elif isinstance(frame_text_or_png, Mapping):
        snap_title = str(frame_text_or_png.get("title") or title)
        snap_body = str(
            frame_text_or_png.get("body") or frame_text_or_png.get("text") or ""
        )
        raw_btns = frame_text_or_png.get("buttons")
        structured = isinstance(raw_btns, Sequence) and not isinstance(
            raw_btns, (str, bytes)
        )
        snap_buttons = (
            tuple(str(b) for b in raw_btns)
            if structured and raw_btns is not None
            else tuple(str(b) for b in buttons)
        )
        if not snap_buttons and (snap_title or snap_body):
            snap_buttons = _infer_buttons_from_text(f"{snap_title} {snap_body}")
        snapshot = ModalSnapshot(
            title=snap_title,
            body=snap_body,
            buttons=snap_buttons,
            role=str(frame_text_or_png.get("role") or "dialog"),
        )
        explicit_modal = bool(
            frame_text_or_png.get("is_modal", bool(snap_title or snap_body))
        )
    else:
        if isinstance(frame_text_or_png, bytes):
            ocr_text = _ocr_png_bytes(frame_text_or_png, ocr_fn)
            if ocr_text is None:
                return _unobserved_result(
                    "clinical modal guard could not observe the frame "
                    "(OCR unavailable, failed or returned no text); refusing"
                )
            observed_text = ocr_text
        else:
            observed_text = str(frame_text_or_png)
        cleaned = observed_text.strip()
        if not cleaned and not title.strip():
            return _unobserved_result(
                "clinical modal guard observed no frame text; refusing"
            )
        inferred_buttons = (
            tuple(str(b) for b in buttons)
            if buttons
            else _infer_buttons_from_text(f"{title} {cleaned}")
        )
        snapshot = ModalSnapshot(
            title=title,
            body=cleaned,
            buttons=inferred_buttons,
        )

    classification = pack.classify(snapshot)
    # A site can add rules, but cannot turn a clinical warning into a
    # dismissible dialog or an ordinary screen.
    if (
        policy_pack is not None
        and classification.category is not ModalCategory.DRUG_ALLERGY_WARNING
    ):
        classification = policy_pack.classify(snapshot)

    if not explicit_modal and classification.category is ModalCategory.UNKNOWN:
        low_text = _norm_text(f"{snapshot.title} {snapshot.body}")
        has_cue = bool(snapshot.title.strip())
        if not has_cue:
            for cue in _UNKNOWN_MODAL_CUES:
                if cue in low_text:
                    has_cue = True
                    break
        if not has_cue:
            return ClinicalModalCheckResult(
                modal_detected=False,
                should_halt=False,
                can_dismiss=False,
                dismiss_button=None,
                classification=None,
                reason="no modal detected on frame",
            )

    if (
        classification.requires_human
        or classification.disposition is ModalDisposition.HALT_FOR_HUMAN
        or classification.category
        in (
            ModalCategory.DRUG_ALLERGY_WARNING,
            ModalCategory.UNSAVED_CHANGES,
            ModalCategory.UNKNOWN,
        )
    ):
        return ClinicalModalCheckResult(
            modal_detected=True,
            should_halt=True,
            can_dismiss=False,
            dismiss_button=None,
            classification=classification,
            reason=classification.reason,
        )

    benign_dispositions = (
        ModalDisposition.KEEP_ALIVE,
        ModalDisposition.DISMISS_SAFE,
    )
    if (
        allow_dismiss_benign
        and classification.disposition in benign_dispositions
        and classification.recommended_button is not None
    ):
        refusal: Optional[str] = None
        clinical_stem = _has_clinical_vocabulary(snapshot)
        if not structured:
            refusal = (
                "benign-looking modal seen only in full-frame text; auto-dismiss "
                "needs a structured modal snapshot"
            )
        elif clinical_stem is not None:
            refusal = (
                f"modal contains clinical/safety vocabulary ({clinical_stem!r}); "
                "never auto-dismissed"
            )
        elif classification.recommended_button not in snapshot.buttons:
            refusal = "recommended button is not one of the modal's own buttons"
        if refusal is None:
            return ClinicalModalCheckResult(
                modal_detected=True,
                should_halt=False,
                can_dismiss=True,
                dismiss_button=classification.recommended_button,
                classification=classification,
                reason=classification.reason,
            )
        return ClinicalModalCheckResult(
            modal_detected=True,
            should_halt=True,
            can_dismiss=False,
            dismiss_button=None,
            classification=classification,
            reason=f"{classification.reason} ({refusal}; halting for operator review)",
        )

    return ClinicalModalCheckResult(
        modal_detected=True,
        should_halt=True,
        can_dismiss=False,
        dismiss_button=classification.recommended_button,
        classification=classification,
        reason=(
            f"{classification.reason} "
            "(auto-dismiss disabled; halting for operator review)"
        ),
    )


def _row_value(row: Mapping[str, Any], key: str) -> Any:
    if key in row:
        return row[key]
    key_low = key.casefold()
    for rk, rv in row.items():
        if str(rk).casefold() == key_low:
            return rv
    return None


def _row_matches_target(
    row: Mapping[str, Any],
    *,
    target_match: Optional[Mapping[str, Any]],
    target_text: Optional[str],
    key_fields: Sequence[str],
) -> bool:
    """Exact normalized match on configured key fields only (never substring).

    ``target_match`` requires every named field to equal its expected value.
    ``target_text`` must equal the value of one of ``key_fields``; other
    columns are never searched, so a label in a free-text column cannot
    select a row.
    """
    if target_match:
        for key, expected in target_match.items():
            exp_norm = _norm_text(expected)
            if not exp_norm or _norm_text(_row_value(row, key)) != exp_norm:
                return False
        return True

    if target_text:
        needle = _norm_text(target_text)
        if not needle:
            return False
        return any(_norm_text(_row_value(row, key)) == needle for key in key_fields)

    return False


def _derive_target_text(
    step: Step,
    params: Optional[Mapping[str, Any]],
    config: Optional[PaginationHookConfig],
    explicit_target_text: Optional[str],
) -> Optional[str]:
    """The pagination target from explicit configuration or a bound parameter.

    Never from the step's anchor label or literal text: an anchor such as
    "Open" names a control, not the row to find.
    """
    if explicit_target_text is not None:
        return explicit_target_text
    if config is not None and config.target_text is not None:
        return config.target_text
    param_name = (
        (config.target_param if config is not None else None)
        or step.target_param
        or step.param
    )
    if param_name and params and param_name in params:
        return str(params[param_name])
    return None


def _build_page_fetcher(
    backend: Any,
    config: Optional[PaginationHookConfig],
    fetch_page: Optional[Callable[[int], Optional[PageSnapshot]]],
    read_page: Optional[Callable[[], Optional[PageSnapshot]]],
    advance_page: Optional[Callable[..., bool]],
) -> Optional[Callable[[int], Optional[PageSnapshot]]]:
    direct_fetch = fetch_page or (config.fetch_page if config is not None else None)
    if callable(direct_fetch):
        return direct_fetch

    reader = (
        read_page
        or (config.read_page if config is not None else None)
        or getattr(backend, "read_table_page", None)
        or getattr(backend, "read_page", None)
    )
    advancer = (
        advance_page
        or (config.advance_page if config is not None else None)
        or getattr(backend, "advance_page", None)
        or getattr(backend, "next_page", None)
    )
    if callable(reader):

        def _stepped_fetch(page_index: int) -> Optional[PageSnapshot]:
            if page_index > 0:
                if not callable(advancer):
                    return None
                try:
                    moved = advancer(page_index)
                except TypeError:
                    moved = advancer()
                if not moved:
                    return None
            return reader()

        return _stepped_fetch

    backend_fetch = getattr(backend, "fetch_page", None)
    if callable(backend_fetch):
        return backend_fetch

    return None


def resolve_paginated_target(
    backend: Any,
    step: Step,
    *,
    config: Optional[PaginationHookConfig] = None,
    params: Optional[Mapping[str, Any]] = None,
    key_fields: Optional[Sequence[str]] = None,
    max_pages: Optional[int] = None,
    target_match: Optional[Mapping[str, Any]] = None,
    target_text: Optional[str] = None,
    fetch_page: Optional[Callable[[int], Optional[PageSnapshot]]] = None,
    read_page: Optional[Callable[[], Optional[PageSnapshot]]] = None,
    advance_page: Optional[Callable[..., bool]] = None,
) -> PaginatedTargetResolution:
    """Traverse a paginated table/worklist using ``pagination.paginate_until_eof``.

    When a target row predicate is supplied (or inferred for non-EOF steps),
    stops cleanly on the page where the matching row is found so the backend
    remains positioned on that page. Cycle detection and ``max_pages`` bounds
    are always enforced by :func:`paginate_until_eof`.
    """
    resolved_keys = tuple(
        key_fields
        if key_fields is not None
        else (config.key_fields if config is not None else ("id",))
    )
    resolved_max_pages = (
        max_pages
        if max_pages is not None
        else (config.max_pages if config is not None else 20)
    )
    resolved_match = (
        target_match
        if target_match is not None
        else (config.target_match if config is not None else None)
    )
    full_eof_mode = (
        step.action is ActionKind.PAGINATE_UNTIL_EOF
        and resolved_match is None
        and target_text is None
        and (config is None or config.target_text is None)
    )
    resolved_text = (
        None
        if full_eof_mode
        else _derive_target_text(step, params, config, target_text)
    )

    fetcher = _build_page_fetcher(backend, config, fetch_page, read_page, advance_page)
    if fetcher is None:
        empty = PaginationResult(
            status=PaginationStatus.RECONCILIATION_REQUIRED,
            rows=(),
            pages_visited=0,
            duplicate_rows_skipped=0,
            expected_total=None,
            observed_total=0,
            page_hashes=(),
            reason="backend provides no pagination page reader",
        )
        return PaginatedTargetResolution(
            found=False,
            status=empty.status,
            matched_row=None,
            page_index=None,
            pagination=empty,
            reason=empty.reason,
        )

    matched_row: Optional[dict[str, Any]] = None
    matched_page: Optional[int] = None
    ambiguous: Optional[str] = None
    want_target = bool(resolved_match or resolved_text)
    # The target must name every key field: pages are deduplicated on that
    # key, so only a full-key match is unique across pages (a name alone can
    # stop on page 0 at a same-name patient whose DOB differs).
    target_error: Optional[str] = None
    key_set = {k.casefold() for k in resolved_keys}
    if not want_target and not full_eof_mode:
        target_error = (
            "no explicit pagination target (target_match, target_text or "
            "target_param) configured for this step"
        )
    elif resolved_match and not key_set <= {str(k).casefold() for k in resolved_match}:
        target_error = (
            f"pagination target_match must name every key field {sorted(resolved_keys)}"
        )
    elif not resolved_match and resolved_text and len(resolved_keys) != 1:
        target_error = (
            f"a single-value pagination target cannot identify a row keyed on "
            f"{sorted(resolved_keys)}; use target_match with every key field"
        )
    if target_error is not None:
        unconfigured = PaginationResult(
            status=PaginationStatus.RECONCILIATION_REQUIRED,
            rows=(),
            pages_visited=0,
            duplicate_rows_skipped=0,
            expected_total=None,
            observed_total=0,
            page_hashes=(),
            reason=target_error,
        )
        return PaginatedTargetResolution(
            found=False,
            status=unconfigured.status,
            matched_row=None,
            page_index=None,
            pagination=unconfigured,
            reason=unconfigured.reason,
        )

    def _guarded_fetch(page_index: int) -> Optional[PageSnapshot]:
        nonlocal matched_row, matched_page, ambiguous
        if matched_row is not None or ambiguous is not None:
            return None
        snap = fetcher(page_index)
        if snap is None:
            return None
        if want_target:
            hits = [
                row
                for row in snap.rows
                if _row_matches_target(
                    row,
                    target_match=resolved_match,
                    target_text=resolved_text,
                    key_fields=resolved_keys,
                )
            ]
            if len(hits) > 1:
                ambiguous = (
                    f"{len(hits)} rows on page {page_index} match the pagination "
                    "target exactly; refusing an ambiguous row"
                )
            elif hits:
                matched_row = dict(hits[0])
                matched_page = page_index
            if hits:
                return PageSnapshot(
                    rows=snap.rows,
                    header_text=None,
                    has_next=False,
                    page_index=page_index,
                )
        return snap

    pag_res = paginate_until_eof(
        _guarded_fetch,
        key_fields=resolved_keys,
        max_pages=resolved_max_pages,
    )

    if pag_res.status in (
        PaginationStatus.CYCLE_DETECTED,
        PaginationStatus.MAX_PAGES_EXCEEDED,
    ):
        return PaginatedTargetResolution(
            found=False,
            status=pag_res.status,
            matched_row=None,
            page_index=None,
            pagination=pag_res,
            reason=pag_res.reason,
        )

    if ambiguous is not None:
        return PaginatedTargetResolution(
            found=False,
            status=PaginationStatus.RECONCILIATION_REQUIRED,
            matched_row=None,
            page_index=None,
            pagination=pag_res,
            reason=ambiguous,
        )

    if want_target:
        if matched_row is not None:
            return PaginatedTargetResolution(
                found=True,
                status=PaginationStatus.COMPLETE,
                matched_row=matched_row,
                page_index=matched_page,
                pagination=pag_res,
                reason=None,
            )
        return PaginatedTargetResolution(
            found=False,
            status=pag_res.status,
            matched_row=None,
            page_index=None,
            pagination=pag_res,
            reason=(
                pag_res.reason
                or f"target row not found across {pag_res.pages_visited} page(s)"
            ),
        )

    is_complete = pag_res.status is PaginationStatus.COMPLETE
    return PaginatedTargetResolution(
        found=is_complete,
        status=pag_res.status,
        matched_row=None,
        page_index=pag_res.pages_visited - 1 if pag_res.pages_visited else None,
        pagination=pag_res,
        reason=pag_res.reason,
    )


def _run_disambiguate_sync(
    fetch_candidates: Callable[
        [], Sequence[TypeAheadCandidate] | Awaitable[Sequence[TypeAheadCandidate]]
    ],
    *,
    primary_key: str,
    primary_value: Any,
    secondary_keys: Mapping[str, Any],
    timeout_s: float,
    poll_interval_s: float,
    settle_polls: int,
) -> DisambiguationResult:
    coro = disambiguate_async(
        fetch_candidates,
        primary_key=primary_key,
        primary_value=primary_value,
        secondary_keys=secondary_keys,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
        settle_polls=settle_polls,
    )
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def select_typeahead_value(
    backend: Any,
    step: Step,
    value: str,
    *,
    config: Optional[TypeAheadHookConfig] = None,
    primary_key: Optional[str] = None,
    secondary_keys: Optional[Mapping[str, Any]] = None,
    expected_readback: Optional[str] = None,
    timeout_s: Optional[float] = None,
    poll_interval_s: Optional[float] = None,
    settle_polls: Optional[int] = None,
    fetch_candidates: Optional[
        Callable[
            [],
            Sequence[TypeAheadCandidate] | Awaitable[Sequence[TypeAheadCandidate]],
        ]
    ] = None,
    select_candidate: Optional[Callable[[TypeAheadCandidate], None]] = None,
    read_value: Optional[Callable[[], Optional[str]]] = None,
    read_selected_fields: Optional[Callable[[], Optional[Mapping[str, Any]]]] = None,
    focus_point: Optional[tuple[int, int]] = None,
) -> TypeAheadSelectionResult:
    """Type query, disambiguate options, select the canonical one, and read back.

    Before the selection is committed the candidate list is re-read and must
    still yield the same unique candidate. After it, the displayed value must
    equal the expected label and, when ``secondary_keys`` carry identifying
    fields (DOB, MRN, ...), a structured read of the selected record must
    match every one of them. There is no coordinate-click fallback.
    """
    resolved_primary_key = (
        primary_key
        if primary_key is not None
        else (config.primary_key if config is not None else "name")
    )
    resolved_secondary = dict(
        secondary_keys
        if secondary_keys is not None
        else (config.secondary_keys if config is not None else {})
    )
    resolved_expected_readback = (
        expected_readback
        if expected_readback is not None
        else (config.expected_readback if config is not None else None)
    )
    if not resolved_secondary and resolved_expected_readback:
        resolved_secondary = {"label": resolved_expected_readback}

    if not resolved_secondary:
        empty_dis = DisambiguationResult(
            status=DisambiguationStatus.HALT_NO_MATCH,
            selected=None,
            matched_candidates=(),
            attempts=0,
            reason="secondary_keys required to disambiguate typeahead candidates",
        )
        return TypeAheadSelectionResult(
            ok=False,
            status=empty_dis.status,
            selected=None,
            readback_value=None,
            readback_matched=False,
            disambiguation=empty_dis,
            reason=empty_dis.reason,
        )

    candidate_provider = (
        fetch_candidates
        or (config.fetch_candidates if config is not None else None)
        or getattr(backend, "read_typeahead_candidates", None)
        or getattr(backend, "typeahead_candidates", None)
    )
    identity_keys = {k: v for k, v in resolved_secondary.items() if k != "label"}
    selector = (
        select_candidate
        or (config.select_candidate if config is not None else None)
        or getattr(backend, "select_typeahead_candidate", None)
    )
    fields_reader = (
        read_selected_fields
        or (config.read_selected_fields if config is not None else None)
        or getattr(backend, "read_typeahead_selection", None)
    )
    pre_input_refusal: Optional[str] = None
    pre_input_status = DisambiguationStatus.HALT_NO_MATCH
    if not callable(candidate_provider):
        pre_input_refusal = (
            "no typeahead candidate provider configured on backend or hook"
        )
        pre_input_status = DisambiguationStatus.HALT_TIMEOUT
    elif not callable(selector):
        # No coordinate-click fallback: a stored x/y can land on a different
        # same-name row once the list re-renders.
        pre_input_refusal = (
            "no typeahead selection handler available on backend or hook"
        )
    elif identity_keys and not callable(fields_reader):
        pre_input_refusal = (
            "typeahead selection carries identifying keys "
            f"{sorted(identity_keys)} but no structured read-back of the "
            "selected record is available; refusing"
        )
    if pre_input_refusal is not None:
        refused = DisambiguationResult(
            status=pre_input_status,
            selected=None,
            matched_candidates=(),
            attempts=0,
            reason=pre_input_refusal,
        )
        return TypeAheadSelectionResult(
            ok=False,
            status=refused.status,
            selected=None,
            readback_value=None,
            readback_matched=False,
            disambiguation=refused,
            reason=pre_input_refusal,
        )
    assert callable(candidate_provider) and callable(selector)

    if focus_point is not None and callable(getattr(backend, "click", None)):
        backend.click(int(focus_point[0]), int(focus_point[1]))

    query_text = (
        config.query_value
        if (config is not None and config.query_value is not None)
        else str(value)
    )
    type_fn = getattr(backend, "type_text", None)
    if callable(type_fn):
        type_fn(query_text)

    disambiguation = _run_disambiguate_sync(
        candidate_provider,
        primary_key=resolved_primary_key,
        primary_value=value,
        secondary_keys=resolved_secondary,
        timeout_s=(
            timeout_s
            if timeout_s is not None
            else (config.timeout_s if config is not None else 2.0)
        ),
        poll_interval_s=(
            poll_interval_s
            if poll_interval_s is not None
            else (config.poll_interval_s if config is not None else 0.05)
        ),
        settle_polls=(
            settle_polls
            if settle_polls is not None
            else (config.settle_polls if config is not None else 2)
        ),
    )

    if (
        disambiguation.status is not DisambiguationStatus.SELECTED
        or disambiguation.selected is None
    ):
        return TypeAheadSelectionResult(
            ok=False,
            status=disambiguation.status,
            selected=None,
            readback_value=None,
            readback_matched=False,
            disambiguation=disambiguation,
            reason=disambiguation.reason,
        )

    selected = disambiguation.selected

    def halt(
        reason: str,
        *,
        readback: Optional[str] = None,
        status: DisambiguationStatus = DisambiguationStatus.HALT_NO_MATCH,
    ) -> TypeAheadSelectionResult:
        return TypeAheadSelectionResult(
            ok=False,
            status=status,
            selected=selected,
            readback_value=readback,
            readback_matched=False,
            disambiguation=disambiguation,
            reason=reason,
        )

    # Re-read the list immediately before committing: the candidate must
    # still be the unique match and unchanged (fields, id and position).
    try:
        fresh = _fetch_candidates_now(candidate_provider)
    except _OBSERVATION_ERRORS:  # an unreadable list is not the same list
        return halt("typeahead candidates could not be re-read before selection")
    recheck = disambiguate_candidates(
        fresh,
        primary_key=resolved_primary_key,
        primary_value=value,
        secondary_keys=resolved_secondary,
    )
    if recheck.status is not DisambiguationStatus.SELECTED or recheck.selected != (
        selected
    ):
        return halt(
            "typeahead candidates changed between disambiguation and selection "
            f"({recheck.reason}); refusing"
        )

    selector(selected)

    reader = (
        read_value
        or (config.read_value if config is not None else None)
        or getattr(backend, "read_typeahead_value", None)
        or getattr(backend, "read_focused_value", None)
    )
    observed: Optional[str] = None
    if callable(reader):
        raw_val = reader()
        observed = None if raw_val is None else str(raw_val)
    elif focus_point is not None and callable(getattr(backend, "text_value_at", None)):
        raw_val = backend.text_value_at(int(focus_point[0]), int(focus_point[1]))
        observed = None if raw_val is None else str(raw_val)

    expected_text = resolved_expected_readback or selected.label
    if observed is None:
        return halt(
            "typeahead read-back value was unavailable after selection",
            status=disambiguation.status,
        )

    if _norm_text(observed) != _norm_text(expected_text):
        return halt(
            f"typeahead read-back mismatch on step '{step.id}': "
            f"expected {expected_text!r}, observed {observed!r}",
            readback=observed,
            status=disambiguation.status,
        )

    if identity_keys:
        assert callable(fields_reader)
        raw_fields = fields_reader()
        if not isinstance(raw_fields, Mapping):
            return halt(
                "typeahead selected-record read-back was unavailable after "
                "selection; refusing",
                readback=observed,
                status=disambiguation.status,
            )
        committed = disambiguate_candidates(
            [TypeAheadCandidate(label=observed, fields=dict(raw_fields))],
            primary_key=resolved_primary_key,
            primary_value=value,
            secondary_keys=identity_keys,
        )
        if committed.status is not DisambiguationStatus.SELECTED:
            return halt(
                f"typeahead selected record on step '{step.id}' does not carry "
                f"the expected identifying keys {sorted(identity_keys)} "
                f"({committed.reason}); wrong record selected",
                readback=observed,
                status=disambiguation.status,
            )

    return TypeAheadSelectionResult(
        ok=True,
        status=DisambiguationStatus.SELECTED,
        selected=selected,
        readback_value=observed,
        readback_matched=True,
        disambiguation=disambiguation,
        reason="selected canonical typeahead option; read-back and identifying keys matched",
        identity_verified=bool(identity_keys),
    )


def _fetch_candidates_now(
    provider: Callable[
        [], Sequence[TypeAheadCandidate] | Awaitable[Sequence[TypeAheadCandidate]]
    ],
) -> list[TypeAheadCandidate]:
    raw = provider()
    if inspect.isawaitable(raw):
        awaitable = raw

        async def _await() -> Sequence[TypeAheadCandidate]:
            return await awaitable

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            raw = asyncio.run(_await())
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                raw = pool.submit(asyncio.run, _await()).result()
    return list(raw)


# ---------------------------------------------------------------------------
# Replayer integration helpers (keep replayer.py call sites to 1-4 lines)
# ---------------------------------------------------------------------------


def _get_clinic_hooks(replayer: Any) -> Optional[ClinicHooksConfig]:
    hooks = getattr(replayer, "clinic_hooks", None)
    if isinstance(hooks, ClinicHooksConfig):
        return hooks
    return None


def _observe_modal(
    replayer: Any,
    hooks: ClinicHooksConfig,
    frame_png: bytes,
) -> tuple[bool, Union[str, bytes, ModalSnapshot, Mapping[str, Any], None]]:
    """Read the current modal: ``(observed, payload)``.

    A structured reader (``hooks.modal_reader`` or ``backend.read_modal``)
    returning ``None`` is an observation that no modal is open. A reader that
    raises is unobserved. Without a reader the full frame goes to OCR.
    """
    reader: Optional[Callable[[], Any]] = None
    if callable(hooks.modal_reader):
        modal_reader = hooks.modal_reader

        def reader() -> Any:
            return modal_reader(frame_png)

    else:
        backend_reader = getattr(replayer.backend, "read_modal", None)
        if callable(backend_reader):
            reader = backend_reader
    if reader is None:
        return True, frame_png
    try:
        return True, reader()
    except _OBSERVATION_ERRORS:  # an unreadable modal is unobserved
        return False, None


def run_clinical_modal_guard(
    replayer: Any,
    step: Step,
    before_png: bytes,
    result: StepResult,
    *,
    before_delivery: bool = False,
    before_interstitial: bool = False,
) -> tuple[bytes, Optional[str]]:
    """Pre-step clinical modal check invoked by Replayer before acting.

    Fails closed: when the guard is enabled and the frame or modal cannot be
    observed, the step is refused. After each benign dismissal the guard
    re-observes (at most :data:`MAX_MODAL_DISMISSALS` times), so a dialog
    stacked behind a dismissed one is classified before the action.
    """
    hooks = _get_clinic_hooks(replayer) or ClinicHooksConfig()
    # A clear or unavailable observation must not inherit a modal classification
    # from an earlier frame/step.
    replayer._last_clinical_modal_check = None
    if (
        hooks.synthetic_fixture is True
        and hooks.check_clinical_modals is False
        and hooks.clinical_modal_policy is None
    ):
        return before_png, None

    def halt(message: str) -> tuple[bytes, Optional[str]]:
        result.safety_halt = True
        result.failure_category = "safety_halt"
        return before_png, message

    vision_ocr = getattr(getattr(replayer, "vision", None), "ocr", None)
    frame = before_png
    dismissals = 0
    while True:
        observed, payload = _observe_modal(replayer, hooks, frame)
        if not observed:
            return halt(
                f"Clinical modal guard could not observe the modal state before "
                f"step '{step.id}'; refusing"
            )
        if payload is None:
            return frame, None

        modal_outcome = check_clinical_modal_on_frame(
            payload,
            allow_dismiss_benign=hooks.allow_dismiss_benign_modals
            and not before_delivery,
            policy_pack=hooks.clinical_modal_policy,
            ocr_fn=vision_ocr if callable(vision_ocr) else None,
        )
        replayer._last_clinical_modal_check = modal_outcome

        # Leave a recognized keep-alive to the declared interstitial's
        # target checks and write fence. Recheck even if it takes no action.
        classification = modal_outcome.classification
        if (
            before_interstitial
            and not before_delivery
            and classification is not None
            and classification.category is ModalCategory.SESSION_TIMEOUT
            and classification.disposition is ModalDisposition.KEEP_ALIVE
            and not classification.requires_human
        ):
            return frame, None

        if modal_outcome.should_halt:
            cat = (
                modal_outcome.classification.category.value
                if modal_outcome.classification is not None
                else "unobserved"
            )
            return halt(
                f"Clinical modal guard halted step '{step.id}' ({cat}): "
                f"{modal_outcome.reason}"
            )

        if not (modal_outcome.can_dismiss and modal_outcome.dismiss_button):
            return frame, None

        if dismissals >= MAX_MODAL_DISMISSALS:
            return halt(
                f"Clinical modal guard halted step '{step.id}': a modal is still "
                f"open after {dismissals} dismissal(s)"
            )
        dismisser = hooks.dismiss_modal_button or getattr(
            replayer.backend, "dismiss_modal", None
        )
        if not callable(dismisser):
            return halt(
                f"Clinical modal guard cannot dismiss benign modal on step "
                f"'{step.id}' (no dismiss_modal handler configured)"
            )
        dismisser(modal_outcome.dismiss_button)
        dismissals += 1
        frame = replayer.backend.screenshot()


def failed_screen_error(
    replayer: Any,
    step: Step,
    frame_png: bytes,
    result: StepResult,
    failed: Sequence[str],
) -> str:
    """Why the run stops when a step did not reach its recorded screen.

    A clinical alert that opened with the step is often the reason, and the
    pre-step guard never sees it because the run ends here. The alert is named
    so the person reading the halt knows. It never turns the failure into a
    pass.
    """
    detail = "; ".join(failed) or "unknown postcondition"
    error = (
        f"Postconditions failed for step '{step.id}' "
        f"({step.intent}): expected screen state not reached "
        f"(semantic drift) — failed: {detail} — run aborted"
    )
    # ``before_delivery``: look only, never dismiss a dialog. The copy keeps
    # an unreadable frame from changing how this failure is recorded.
    _, alert = run_clinical_modal_guard(
        replayer, step, frame_png, result.model_copy(), before_delivery=True
    )
    if alert is None:
        return error
    check: Optional[ClinicalModalCheckResult] = getattr(
        replayer, "_last_clinical_modal_check", None
    )
    if check is None:
        return error
    found = check.classification
    if found is None or found.category is not ModalCategory.DRUG_ALLERGY_WARNING:
        return error
    result.safety_halt = True
    return f"{error}. The screen shows a {found.category.value}: {check.reason}"


def delivery_refusal(
    replayer: Any,
    workflow: Workflow,
    step: Step,
    result: StepResult,
    params: Mapping[str, Any],
    *,
    api: bool,
) -> Optional[str]:
    """API saves bypass GUI step gates. Commit clicks must use per-save approval."""
    from openadapt_flow.approval_mode.model import ApprovalMode
    from openadapt_flow.risk import requires_per_save_approval

    # A local save with no identity contract skips fresh target resolution.
    # Inspect it here, after approval, just as we do an API delivery.
    if api or (
        replayer._step_is_consequential(step, workflow)
        and not replayer._step_needs_consequential_revalidation(step, workflow)
    ):
        try:
            frame = replayer.backend.screenshot()
        except _OBSERVATION_ERRORS:
            return "Could not observe alerts before delivery"
        _, error = run_clinical_modal_guard(
            replayer, step, frame, result, before_delivery=True
        )
        if error:
            return error
    voice = replayer.voice_binding
    voice_write = voice is not None and voice.is_write(step)
    if requires_per_save_approval(step) or voice_write:
        from openadapt_flow.runtime.test_copy import IsolationCheckError, _Trial

        trial = getattr(replayer, "_test_copy_trial", None)
        if type(trial) is _Trial and not api and not voice_write:
            try:
                if trial.permits(replayer, step.id):
                    result.test_copy_approved = True
                    return None
            except IsolationCheckError as exc:
                return str(exc)
        gate = replayer.approval_gate
        if (
            gate is None
            or gate.mode is not ApprovalMode.EACH_ITEM
            or not gate.approved_by_person(step, result)
        ):
            return "This commit requires explicit per-save approval (each_item)"
    if voice_write:
        try:
            voice.pre_write(workflow, step, params)
        except ValueError as exc:
            return str(exc)
    return None


def try_paginated_resolve(
    replayer: Any,
    step: Step,
    before_png: bytes,
    bundle_dir: Path,
    workflow: Workflow,
    params: Mapping[str, RuntimeParamScalar],
    target_missed: Optional[str],
    result: StepResult,
    prior_error: Optional[str],
) -> tuple[Optional[Resolution], Optional[Region], bytes, Optional[str]]:
    """Traverse paginated pages when a configured step's target is off-page.

    Runs only for step ids in ``pagination_by_step``; the Replayer calls it
    after its target retry ladder has missed.
    """
    hooks = _get_clinic_hooks(replayer)
    if hooks is None:
        return None, None, before_png, prior_error
    cfg = hooks.pagination_by_step.get(step.id)
    if cfg is None:
        return None, None, before_png, prior_error

    pag = resolve_paginated_target(
        replayer.backend,
        step,
        config=cfg,
        params=params,
    )
    replayer._last_pagination_resolution = pag
    if not pag.found:
        result.safety_halt = True
        result.failure_category = "safety_halt"
        return (
            None,
            None,
            before_png,
            f"Paginated target resolution halted on step '{step.id}' "
            f"({pag.status.value}): {pag.reason}",
        )

    fresh_png = replayer.backend.screenshot()
    resolution, matched_region, err = replayer._resolve_step_target(
        step, fresh_png, bundle_dir, workflow, target_missed
    )
    if resolution is None or err is not None:
        return resolution, matched_region, fresh_png, err
    band_error = _matched_row_band_error(
        replayer, step, fresh_png, resolution, pag.matched_row, cfg.key_fields
    )
    if band_error is not None:
        result.safety_halt = True
        result.failure_category = "safety_halt"
        return None, None, fresh_png, band_error
    return resolution, matched_region, fresh_png, err


def _matched_row_band_error(
    replayer: Any,
    step: Step,
    png: bytes,
    resolution: Resolution,
    matched_row: Optional[Mapping[str, Any]],
    key_fields: Sequence[str],
) -> Optional[str]:
    """Refuse unless the resolved point's row shows the matched row's keys.

    Pagination finds the row by its key fields, but the click goes where the
    recorded anchor re-resolves on the new page; a per-row "Open" anchor can
    resolve on any row. The click is bound to the found row by reading the
    resolved point's own text row and requiring every key value in it.
    """
    refuse = f"Paginated target on step '{step.id}' "
    if not matched_row:
        return refuse + "has no matched row to bind the click to; refusing"
    values = [_norm_text(_row_value(matched_row, key)) for key in key_fields]
    if not all(values):
        return refuse + "matched row lacks a key field value; refusing"
    ocr = getattr(getattr(replayer, "vision", None), "ocr", None)
    try:
        lines = list(ocr(png, region=None)) if callable(ocr) else []
        px, py = int(resolution.point[0]), int(resolution.point[1])
        band_height = step.anchor.region[3] if step.anchor is not None else 32
        band = identity_mod.band_region(
            (px, py), band_height, replayer.backend.viewport
        )
        row_lines = identity_mod.lines_near_point(
            [
                line
                for line in lines
                if str(line.text).strip()
                and identity_mod.regions_intersect(tuple(line.region), band)
            ],
            py,
        )
    except Exception as exc:  # noqa: BLE001 - any read failure fails closed
        return refuse + f"could not read the resolved row ({exc}); refusing"
    row_text = f" {_norm_text(' '.join(str(line.text) for line in row_lines))} "
    missing = [
        key
        for key, value in zip(key_fields, values)
        if not re.search(rf"(?<!\w){re.escape(value)}(?!\w)", row_text)
    ]
    if missing:
        return (
            refuse + f"resolved to a row that does not show the found row's "
            f"{sorted(missing)}; refusing a click on another row"
        )
    return None


def typeahead_owns_step(replayer: Any, step: Step, workflow: Workflow) -> bool:
    """Whether the typeahead hook delivers ``step``.

    Only a ``SELECT_OPTION`` step listed in ``typeahead_by_step`` that is
    neither consequential nor identity-armed. A configured step that fails
    these conditions runs the Replayer's own guarded selection path. Owning
    a step never waives its selection contract: the Replayer evaluates the
    step's own contract first (see ``_selection_contract_error``) and the
    hook adds :func:`typeahead_contract_error` on top.
    """
    hooks = _get_clinic_hooks(replayer)
    if hooks is None or step.id not in hooks.typeahead_by_step:
        return False
    if step.action is not ActionKind.SELECT_OPTION or step.identity_armed:
        return False
    return not replayer._step_is_consequential(step, workflow)


def typeahead_contract_error(
    replayer: Any, step: Step, workflow: Workflow
) -> Optional[str]:
    """Fail-closed refusal for a typeahead-owned step before any input.

    Applies in addition to the step's own selection contract. The hook's
    evidence is disambiguation plus structured read-back; it carries no typed
    delivery receipt, so it refuses under production qualification guards,
    qualification observers and fault drills, and on remote actuation
    backends, exactly as an untyped dropdown choice does.
    """
    hooks = _get_clinic_hooks(replayer)
    if hooks is None or step.id not in hooks.typeahead_by_step:
        return None
    cfg = hooks.typeahead_by_step[step.id]
    if (
        replayer._typed_remote_receipt_required()
        or getattr(replayer, "production_qualification_guard", None) is not None
        or getattr(replayer, "qualification_environment_observer", None) is not None
        or getattr(replayer, "qualification_fault_driver", None) is not None
        or isinstance(replayer.backend, RemoteActuationBackend)
    ):
        return (
            f"Step '{step.id}' selects a typeahead option without a typed "
            "delivery receipt; refusing before input"
        )
    if not cfg.secondary_keys and not cfg.expected_readback:
        return (
            f"Step '{step.id}' typeahead hook has no secondary keys to "
            "disambiguate candidates; refusing before input"
        )
    return None


def handles_step_action(replayer: Any, step: Step, workflow: Workflow) -> bool:
    """Return True when clinic_hooks owns execution for ``step``."""
    if step.action in (ActionKind.EXTRACT, ActionKind.PAGINATE_UNTIL_EOF):
        return True
    return typeahead_owns_step(replayer, step, workflow)


def act_clinic_step(
    replayer: Any,
    step: Step,
    resolution: Optional[Resolution],
    params: Mapping[str, RuntimeParamScalar],
    result: StepResult,
    workflow: Workflow,
) -> Optional[str]:
    """Execute an EXTRACT, PAGINATE_UNTIL_EOF or typeahead-owned step on Replayer."""
    if step.action is ActionKind.EXTRACT:
        return extract_step.act(replayer, step, workflow, params, result)
    hooks = _get_clinic_hooks(replayer)

    def halt(message: str) -> str:
        result.safety_halt = True
        result.failure_category = "safety_halt"
        return message

    if step.action is ActionKind.PAGINATE_UNTIL_EOF:
        cfg = hooks.pagination_by_step.get(step.id) if hooks is not None else None
        pag = resolve_paginated_target(
            replayer.backend,
            step,
            config=cfg,
            params=params,
        )
        replayer._last_pagination_resolution = pag
        if not pag.found:
            return halt(
                f"Pagination step '{step.id}' halted ({pag.status.value}): {pag.reason}"
            )
        return None

    if hooks is None or not typeahead_owns_step(replayer, step, workflow):
        return halt(f"Step '{step.id}' has no active clinic hook handler")

    contract_error = replayer._selection_contract_error(step, workflow)
    if contract_error is not None:
        return halt(contract_error)
    ta_cfg = hooks.typeahead_by_step[step.id]
    if step.param is not None and step.param in params:
        raw_val = str(params[step.param])
    elif step.text is not None:
        raw_val = step.text
    elif ta_cfg.query_value is not None:
        raw_val = ta_cfg.query_value
    else:
        return halt(f"Typeahead step '{step.id}' has no query value or parameter")

    refusal = replayer._delivery_authorization_refusal(workflow, params, step, result)
    if refusal is not None:
        return refusal
    replayer._require_qualification_environment_current()
    focus_pt = (
        (int(resolution.point[0]), int(resolution.point[1]))
        if resolution is not None
        else None
    )
    ta_out = replayer._deliver_backend_call(
        result,
        lambda: select_typeahead_value(
            replayer.backend,
            step,
            raw_val,
            config=ta_cfg,
            focus_point=focus_pt,
        ),
    )
    replayer._last_typeahead_selection = ta_out
    result.input_verified = ta_out.ok
    if not ta_out.ok:
        return halt(
            f"Typeahead step '{step.id}' halted ({ta_out.status.value}): "
            f"{ta_out.reason}"
        )
    return None
