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
from openadapt_flow.typeahead import (
    DisambiguationResult,
    DisambiguationStatus,
    TypeAheadCandidate,
    disambiguate_async,
)

if TYPE_CHECKING:
    from openadapt_flow.runtime.authorization import RuntimeParamScalar

__all__ = [
    "ClinicHooksConfig",
    "ClinicalModalCheckResult",
    "PaginatedTargetResolution",
    "PaginationHookConfig",
    "TypeAheadHookConfig",
    "TypeAheadSelectionResult",
    "act_clinic_step",
    "check_clinical_modal_on_frame",
    "handles_step_action",
    "resolve_paginated_target",
    "run_clinical_modal_guard",
    "runtime_clinical_modal_policy_pack",
    "select_typeahead_value",
    "try_paginated_resolve",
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


@dataclass(frozen=True)
class ClinicHooksConfig:
    """Opt-in runtime hook configuration attached to a Replayer."""

    clinical_modal_policy: Optional[ModalPolicyPack] = None
    check_clinical_modals: bool = False
    allow_dismiss_benign_modals: bool = False
    modal_reader: Optional[
        Callable[[bytes], Union[str, bytes, ModalSnapshot, Mapping[str, Any], None]]
    ] = None
    dismiss_modal_button: Optional[Callable[[str], None]] = None
    pagination_by_step: Mapping[str, PaginationHookConfig] = field(default_factory=dict)
    default_pagination: Optional[PaginationHookConfig] = None
    typeahead_by_step: Mapping[str, TypeAheadHookConfig] = field(default_factory=dict)


def _norm_text(value: Any) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split()).strip().casefold()


def runtime_clinical_modal_policy_pack() -> ModalPolicyPack:
    """Return the runtime clinical modal pack with highest-priority safety halts."""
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
) -> str:
    fn = ocr_fn
    if fn is None:
        try:
            import openadapt_flow.vision as vision_mod

            fn = getattr(vision_mod, "ocr", None)
        except (ImportError, ModuleNotFoundError):
            return ""
    if not callable(fn):
        return ""
    try:
        raw = fn(png_bytes)
    except (OSError, ValueError, RuntimeError, TypeError):
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, Sequence):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif hasattr(item, "text"):
                parts.append(str(getattr(item, "text")))
            elif isinstance(item, Mapping) and "text" in item:
                parts.append(str(item["text"]))
        return " ".join(p for p in parts if p.strip())
    return str(raw) if raw is not None else ""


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
    """
    pack = policy_pack or runtime_clinical_modal_policy_pack()
    explicit_modal = False

    if isinstance(frame_text_or_png, ModalSnapshot):
        snapshot = frame_text_or_png
        explicit_modal = True
    elif isinstance(frame_text_or_png, Mapping):
        snap_title = str(frame_text_or_png.get("title") or title)
        snap_body = str(
            frame_text_or_png.get("body") or frame_text_or_png.get("text") or ""
        )
        raw_btns = frame_text_or_png.get("buttons")
        snap_buttons = (
            tuple(str(b) for b in raw_btns)
            if isinstance(raw_btns, Sequence) and not isinstance(raw_btns, (str, bytes))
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
            observed_text = _ocr_png_bytes(frame_text_or_png, ocr_fn)
        else:
            observed_text = str(frame_text_or_png)
        cleaned = observed_text.strip()
        if not cleaned and not title.strip():
            return ClinicalModalCheckResult(
                modal_detected=False,
                should_halt=False,
                can_dismiss=False,
                dismiss_button=None,
                classification=None,
                reason="no modal text observed on frame",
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
        dismiss_button=classification.recommended_button,
        classification=classification,
        reason=(
            f"{classification.reason} "
            "(auto-dismiss disabled; halting for operator review)"
        ),
    )


def _row_matches_target(
    row: Mapping[str, Any],
    *,
    target_match: Optional[Mapping[str, Any]],
    target_text: Optional[str],
) -> bool:
    if target_match:
        for key, expected in target_match.items():
            exp_norm = _norm_text(expected)
            if not exp_norm:
                return False
            actual = row.get(key)
            if actual is None:
                key_low = key.casefold()
                for rk, rv in row.items():
                    if str(rk).casefold() == key_low:
                        actual = rv
                        break
            if _norm_text(actual) != exp_norm:
                return False
        return True

    if target_text:
        needle = _norm_text(target_text)
        if not needle:
            return False
        for rv in row.values():
            hay = _norm_text(rv)
            if hay == needle or needle in hay:
                return True
        return False

    return False


def _derive_target_text(
    step: Step,
    params: Optional[Mapping[str, Any]],
    config: Optional[PaginationHookConfig],
    explicit_target_text: Optional[str],
) -> Optional[str]:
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
    if step.anchor is not None and step.anchor.ocr_text:
        return step.anchor.ocr_text
    if step.text:
        return step.text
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
    want_target = bool(resolved_match or resolved_text)

    def _guarded_fetch(page_index: int) -> Optional[PageSnapshot]:
        nonlocal matched_row, matched_page
        if matched_row is not None:
            return None
        snap = fetcher(page_index)
        if snap is None:
            return None
        if want_target:
            for row in snap.rows:
                if _row_matches_target(
                    row,
                    target_match=resolved_match,
                    target_text=resolved_text,
                ):
                    matched_row = dict(row)
                    matched_page = page_index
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
    focus_point: Optional[tuple[int, int]] = None,
) -> TypeAheadSelectionResult:
    """Type query, disambiguate dropdown options, select canonical item, and check read-back."""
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
    if not callable(candidate_provider):
        no_provider = DisambiguationResult(
            status=DisambiguationStatus.HALT_TIMEOUT,
            selected=None,
            matched_candidates=(),
            attempts=0,
            reason="no typeahead candidate provider configured on backend or hook",
        )
        return TypeAheadSelectionResult(
            ok=False,
            status=no_provider.status,
            selected=None,
            readback_value=None,
            readback_matched=False,
            disambiguation=no_provider,
            reason=no_provider.reason,
        )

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
    selector = (
        select_candidate
        or (config.select_candidate if config is not None else None)
        or getattr(backend, "select_typeahead_candidate", None)
    )
    if callable(selector):
        selector(selected)
    elif (
        "x" in selected.fields
        and "y" in selected.fields
        and callable(getattr(backend, "click", None))
    ):
        backend.click(int(selected.fields["x"]), int(selected.fields["y"]))
    else:
        return TypeAheadSelectionResult(
            ok=False,
            status=DisambiguationStatus.HALT_NO_MATCH,
            selected=selected,
            readback_value=None,
            readback_matched=False,
            disambiguation=disambiguation,
            reason="no typeahead selection handler available on backend or hook",
        )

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
        return TypeAheadSelectionResult(
            ok=False,
            status=disambiguation.status,
            selected=selected,
            readback_value=None,
            readback_matched=False,
            disambiguation=disambiguation,
            reason="typeahead read-back value was unavailable after selection",
        )

    matched = _norm_text(observed) == _norm_text(expected_text)
    if not matched:
        return TypeAheadSelectionResult(
            ok=False,
            status=disambiguation.status,
            selected=selected,
            readback_value=observed,
            readback_matched=False,
            disambiguation=disambiguation,
            reason=(
                f"typeahead read-back mismatch on step '{step.id}': "
                f"expected {expected_text!r}, observed {observed!r}"
            ),
        )

    return TypeAheadSelectionResult(
        ok=True,
        status=DisambiguationStatus.SELECTED,
        selected=selected,
        readback_value=observed,
        readback_matched=True,
        disambiguation=disambiguation,
        reason="selected canonical typeahead option and read-back matched",
    )


# ---------------------------------------------------------------------------
# Replayer integration helpers (keep replayer.py call sites to 1-4 lines)
# ---------------------------------------------------------------------------


def _get_clinic_hooks(replayer: Any) -> Optional[ClinicHooksConfig]:
    hooks = getattr(replayer, "clinic_hooks", None)
    if isinstance(hooks, ClinicHooksConfig):
        return hooks
    return None


def run_clinical_modal_guard(
    replayer: Any,
    step: Step,
    before_png: bytes,
    result: StepResult,
) -> tuple[bytes, Optional[str]]:
    """Pre-step clinical modal check invoked by Replayer before acting."""
    hooks = _get_clinic_hooks(replayer)
    if hooks is None or not (
        hooks.check_clinical_modals or hooks.clinical_modal_policy is not None
    ):
        return before_png, None

    payload: Union[str, bytes, ModalSnapshot, Mapping[str, Any], None] = None
    if callable(hooks.modal_reader):
        payload = hooks.modal_reader(before_png)
    else:
        backend_reader = getattr(replayer.backend, "read_modal", None)
        if callable(backend_reader):
            payload = backend_reader()
        else:
            payload = before_png

    if payload is None:
        return before_png, None

    vision_ocr = getattr(getattr(replayer, "vision", None), "ocr", None)
    modal_outcome = check_clinical_modal_on_frame(
        payload,
        allow_dismiss_benign=hooks.allow_dismiss_benign_modals,
        policy_pack=hooks.clinical_modal_policy,
        ocr_fn=vision_ocr if callable(vision_ocr) else None,
    )
    replayer._last_clinical_modal_check = modal_outcome

    if modal_outcome.should_halt:
        result.safety_halt = True
        result.failure_category = "safety_halt"
        cat = (
            modal_outcome.classification.category.value
            if modal_outcome.classification is not None
            else "unknown"
        )
        return (
            before_png,
            f"Clinical modal guard halted step '{step.id}' ({cat}): "
            f"{modal_outcome.reason}",
        )

    if modal_outcome.can_dismiss and modal_outcome.dismiss_button is not None:
        dismisser = hooks.dismiss_modal_button or getattr(
            replayer.backend, "dismiss_modal", None
        )
        if not callable(dismisser):
            result.safety_halt = True
            result.failure_category = "safety_halt"
            return (
                before_png,
                f"Clinical modal guard cannot dismiss benign modal on step "
                f"'{step.id}' (no dismiss_modal handler configured)",
            )
        dismisser(modal_outcome.dismiss_button)
        fresh = replayer.backend.screenshot()
        return fresh, None

    return before_png, None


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
    """Traverse paginated pages when a step's target is off-page."""
    hooks = _get_clinic_hooks(replayer)
    if hooks is None:
        return None, None, before_png, prior_error
    cfg = hooks.pagination_by_step.get(step.id) or hooks.default_pagination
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
    return resolution, matched_region, fresh_png, err


def handles_step_action(replayer: Any, step: Step) -> bool:
    """Return True when clinic_hooks owns execution for ``step``."""
    if step.action is ActionKind.PAGINATE_UNTIL_EOF:
        return True
    hooks = _get_clinic_hooks(replayer)
    if hooks is None:
        return False
    return step.id in hooks.typeahead_by_step


def act_clinic_step(
    replayer: Any,
    step: Step,
    resolution: Optional[Resolution],
    params: Mapping[str, RuntimeParamScalar],
    result: StepResult,
) -> Optional[str]:
    """Execute a PAGINATE_UNTIL_EOF or typeahead-configured step on Replayer."""
    hooks = _get_clinic_hooks(replayer)

    if step.action is ActionKind.PAGINATE_UNTIL_EOF:
        cfg = (
            hooks.pagination_by_step.get(step.id) or hooks.default_pagination
            if hooks is not None
            else None
        )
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
                f"Pagination step '{step.id}' halted ({pag.status.value}): {pag.reason}"
            )
        return None

    if hooks is not None and step.id in hooks.typeahead_by_step:
        ta_cfg = hooks.typeahead_by_step[step.id]
        if step.param is not None and step.param in params:
            raw_val = str(params[step.param])
        elif step.text is not None:
            raw_val = step.text
        elif ta_cfg.query_value is not None:
            raw_val = ta_cfg.query_value
        else:
            result.safety_halt = True
            result.failure_category = "safety_halt"
            return f"Typeahead step '{step.id}' has no query value or parameter"

        focus_pt = (
            (int(resolution.point[0]), int(resolution.point[1]))
            if resolution is not None
            else None
        )
        ta_out = select_typeahead_value(
            replayer.backend,
            step,
            raw_val,
            config=ta_cfg,
            focus_point=focus_pt,
        )
        replayer._last_typeahead_selection = ta_out
        result.input_verified = ta_out.readback_matched
        if not ta_out.ok:
            result.safety_halt = True
            result.failure_category = "safety_halt"
            return (
                f"Typeahead step '{step.id}' halted ({ta_out.status.value}): "
                f"{ta_out.reason}"
            )
        return None

    return f"Step '{step.id}' has no active clinic hook handler"
