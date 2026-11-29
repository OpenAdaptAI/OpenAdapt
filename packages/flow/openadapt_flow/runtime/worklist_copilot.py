"""Interactive worklist draft-to-commit co-pilot loop for DOM and pixel surfaces.

Runs a batch of worklist items across DOM backends and pixel/Canvas/RDP/Citrix
backends (``CanvasBrowserBackend``, ``RemoteDisplayBackend``,
``CitrixWorkspaceBackend``, or ``MixedCanvasDOMBackend``) under a strict
draft-only boundary:

1. **Stage Draft:** calls ``stage_fn(item)`` to populate fields into the
   portal or remote-display draft. The runner enforces ``draft_only=True`` by
   construction and refuses any stage function that attempts to execute a
   ``Sign``, ``Submit``, or ``Commit`` action directly.
2. **PrepareCard Exception Pause:** when staging hits an ungrounded choice or
   modal halt, builds a zero-PHI ``PrepareCard`` (via
   :mod:`openadapt_flow.cloud_prepare_bridge` for DOM halts or
   :mod:`openadapt_flow.pixel_prepare_card` for pixel/Canvas/Citrix halts),
   waits for operator resolution, and resumes staging (or skips/stops cleanly
   if rejected).
3. **Await Physical Human Commit:** transitions to ``AWAITING_HUMAN_COMMIT``
   and polls ``commit_observer(item)`` until the physician or operator
   physically clicks ``Sign``/``Commit``, skips the item, or times out.
4. **Post-Sign Read-Back and Receipt Minting:** runs ``readback_verifier(item)``
   after the human's physical commit. Only when read-back confirms the
   committed state does it mint a signed per-item SHA-256/Ed25519 receipt
   (``VERIFIED_COMMITTED``) and advance immediately to the next item. Any
   mismatch or indeterminate read-back marks ``RECONCILIATION_REQUIRED`` and
   stops the batch without minting a verified receipt.
5. **Batch Summary:** returns a :class:`WorklistBatchResult` with per-item
   receipts, status counts, and a zero-PHI SHA-256 Merkle batch digest
   compatible with :mod:`openadapt.cohort_receipt`.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import inspect
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Literal, Mapping, Optional, Sequence

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from openadapt_flow.cloud_prepare_bridge import (
    assert_prepare_card_zero_phi,
    canonical_json,
    form_halt_to_prepare_card,
    prepare_resolution_to_human_input,
)
from openadapt_flow.copilot_protocol import (
    FormHaltItem,
    HumanDecisionAction,
    HumanResolutionInput,
)
from openadapt_flow.pixel_prepare_card import (
    OcrWord,
    diff_popup_region,
    extract_pixel_prepare_card,
    pixel_prepare_card_to_form_halt,
)

WORKLIST_ITEM_RECEIPT_SCHEMA = "openadapt.worklist-item-receipt/v1"
WORKLIST_BATCH_SCHEMA = "openadapt.worklist-copilot-batch/v1"

_PIXEL_BACKEND_CLASS_NAMES = frozenset(
    {
        "CanvasBrowserBackend",
        "RemoteDisplayBackend",
        "CitrixWorkspaceBackend",
        "FreeRDPBackend",
    }
)

_FORBIDDEN_COMMIT_ACTION_RE = re.compile(
    r"(?:^|[\s:_\-/])(?:sign|submit|commit|finalize|e-?sign|attest|approve_and_sign|send_claim)(?:$|[\s:_\-/])",
    re.IGNORECASE,
)

_FORBIDDEN_BACKEND_METHODS = frozenset(
    {
        "sign",
        "submit",
        "commit",
        "finalize",
        "click_sign",
        "click_submit",
        "click_commit",
        "execute_commit",
    }
)


class CommitActionRefusedError(RuntimeError):
    """Raised when code attempts to execute a commit action in draft-only mode."""

    def __init__(self, action: str, detail: str = "") -> None:
        self.action = action
        suffix = f" ({detail})" if detail else ""
        super().__init__(
            f"Refused automatic commit action {action!r}; "
            f"WorklistDraftToCommitRunner enforces draft_only=True{suffix}."
        )


class ItemStatus(str, Enum):
    """Lifecycle status for one item in a draft-to-commit worklist batch."""

    PENDING = "pending"
    STAGING = "staging"
    AWAITING_PREPARE_RESOLUTION = "awaiting_prepare_resolution"
    AWAITING_HUMAN_COMMIT = "awaiting_human_commit"
    VERIFIED_COMMITTED = "verified_committed"
    SKIPPED = "skipped"
    TIMED_OUT_UNCOMMITTED = "timed_out_uncommitted"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    HALTED = "halted"


class SurfaceKind(str, Enum):
    """Execution surface kind for a worklist co-pilot session."""

    DOM = "dom"
    PIXEL = "pixel"


class CommitObserverState(str, Enum):
    """State reported by a commit observer poll."""

    WAITING = "waiting"
    COMMITTED = "committed"
    SKIPPED = "skipped"
    ABORTED = "aborted"


class PrepareRejectPolicy(str, Enum):
    """How the runner reacts when an operator rejects a PrepareCard."""

    STOP_BATCH = "stop_batch"
    SKIP_ITEM = "skip_item"


_COHORT_NORMALIZED_STATUS: dict[ItemStatus, str] = {
    ItemStatus.VERIFIED_COMMITTED: "verified",
    ItemStatus.SKIPPED: "silently_dropped",
    ItemStatus.RECONCILIATION_REQUIRED: "reconciliation_required",
    ItemStatus.HALTED: "halted_for_human",
    ItemStatus.TIMED_OUT_UNCOMMITTED: "halted_for_human",
    ItemStatus.PENDING: "halted_for_human",
    ItemStatus.STAGING: "halted_for_human",
    ItemStatus.AWAITING_PREPARE_RESOLUTION: "halted_for_human",
    ItemStatus.AWAITING_HUMAN_COMMIT: "halted_for_human",
}

_COHORT_EXPORT_STATUS: dict[ItemStatus, str] = {
    ItemStatus.VERIFIED_COMMITTED: "committed",
    ItemStatus.SKIPPED: "skipped",
    ItemStatus.RECONCILIATION_REQUIRED: "reconciliation_required",
    ItemStatus.HALTED: "halted",
    ItemStatus.TIMED_OUT_UNCOMMITTED: "halted",
    ItemStatus.PENDING: "halted",
    ItemStatus.STAGING: "halted",
    ItemStatus.AWAITING_PREPARE_RESOLUTION: "halted",
    ItemStatus.AWAITING_HUMAN_COMMIT: "halted",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_bytes(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")


def _public_key_metadata(public_key: Ed25519PublicKey) -> tuple[str, str, str]:
    """Return ``(fingerprint_sha256, key_id, public_key_b64)`` for an Ed25519 key."""
    raw_pub = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    fingerprint = _sha256_hex(raw_pub)
    key_id = f"ed25519:{fingerprint[:16]}"
    pub_b64 = base64.b64encode(raw_pub).decode("ascii")
    return fingerprint, key_id, pub_b64


def compute_cohort_leaf_digest(
    item_id: str,
    status: ItemStatus,
    receipt_digest: str,
) -> str:
    """Compute a zero-PHI SHA-256 leaf digest matching ``openadapt.cohort_receipt``."""
    item_id_hash = _sha256_hex(item_id.encode("utf-8"))
    normalized_status = _COHORT_NORMALIZED_STATUS[status]
    leaf_payload = {
        "item_id_hash": item_id_hash,
        "status": normalized_status,
        "receipt_digest": receipt_digest,
    }
    return _sha256_hex(_canonical_bytes(leaf_payload))


def compute_cohort_merkle_root(leaf_digests: Sequence[str]) -> str:
    """Compute the domain-separated SHA-256 Merkle root matching ``openadapt.cohort_receipt``."""
    if not leaf_digests:
        return _sha256_hex(b"")
    level: list[bytes] = [
        hashlib.sha256(b"\x00" + digest.encode("ascii")).digest()
        for digest in leaf_digests
    ]
    while len(level) > 1:
        next_level: list[bytes] = []
        for idx in range(0, len(level), 2):
            left = level[idx]
            right = level[idx + 1] if idx + 1 < len(level) else left
            next_level.append(hashlib.sha256(b"\x01" + left + right).digest())
        level = next_level
    return level[0].hex()


def detect_surface_kind(backend: Any) -> SurfaceKind:
    """Infer whether ``backend`` is a DOM backend or a pixel/Canvas/RDP/Citrix backend."""
    if backend is None:
        return SurfaceKind.DOM
    active_mode = getattr(backend, "active_mode", None)
    if active_mode == "canvas":
        return SurfaceKind.PIXEL
    if active_mode == "dom":
        return SurfaceKind.DOM

    mro_names = {cls.__name__ for cls in type(backend).__mro__}
    if mro_names & _PIXEL_BACKEND_CLASS_NAMES:
        return SurfaceKind.PIXEL

    has_screenshot = callable(getattr(backend, "screenshot", None))
    has_dom = any(
        hasattr(backend, attr)
        for attr in ("current_url", "locate_structural", "query_structural", "page_url")
    )
    if has_screenshot and not has_dom:
        return SurfaceKind.PIXEL
    return SurfaceKind.DOM


def is_forbidden_commit_action(action_label: str) -> bool:
    """Return True when ``action_label`` names a forbidden commit/sign/submit action."""
    cleaned = action_label.strip()
    if not cleaned:
        return False
    return _FORBIDDEN_COMMIT_ACTION_RE.search(cleaned) is not None


def assert_draft_only_action(action_label: str) -> None:
    """Refuse any action label that attempts to click Sign, Submit, or Commit."""
    if is_forbidden_commit_action(action_label):
        raise CommitActionRefusedError(action_label)


class DraftOnlyBackendProxy:
    """Wrapper around a DOM or pixel backend that blocks commit/sign actions."""

    def __init__(
        self,
        backend: Any,
        *,
        forbidden_regions: Sequence[tuple[int, int, int, int]] = (),
    ) -> None:
        self._backend = backend
        self._forbidden_regions = tuple(forbidden_regions)

    @property
    def draft_only(self) -> Literal[True]:
        return True

    @property
    def surface_kind(self) -> SurfaceKind:
        return detect_surface_kind(self._backend)

    def _check_point(self, x: int, y: int) -> None:
        for rx, ry, rw, rh in self._forbidden_regions:
            if rx <= x < rx + rw and ry <= y < ry + rh:
                raise CommitActionRefusedError(
                    f"click({x},{y})",
                    detail="coordinates fall inside the forbidden commit button region",
                )

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        self._check_point(int(x), int(y))
        self._backend.click(int(x), int(y), double=double)

    def click_control(self, label: str, *args: Any, **kwargs: Any) -> Any:
        assert_draft_only_action(label)
        return self._backend.click_control(label, *args, **kwargs)

    def click_button(self, label: str, *args: Any, **kwargs: Any) -> Any:
        assert_draft_only_action(label)
        return self._backend.click_button(label, *args, **kwargs)

    def screenshot(self) -> bytes:
        return self._backend.screenshot()

    def type_text(self, text: str) -> None:
        self._backend.type_text(text)

    def press(self, key: str) -> None:
        self._backend.press(key)

    def scroll(self, dx: int, dy: int) -> None:
        self._backend.scroll(dx, dy)

    def __getattr__(self, name: str) -> Any:
        lower = name.lower()
        if lower in _FORBIDDEN_BACKEND_METHODS or is_forbidden_commit_action(lower):
            raise CommitActionRefusedError(
                name,
                detail="backend method is blocked by draft-only proxy",
            )
        return getattr(self._backend, name)


@dataclass(frozen=True)
class PixelHaltContext:
    """Pixel-surface modal or dropdown halt context for zero-PHI PrepareCard extraction."""

    after_png: bytes
    field_label: str
    before_png: Optional[bytes] = None
    portal_origin: str = ""
    card_id: Optional[str] = None
    staged_bindings: Mapping[int, str] = field(default_factory=dict)
    known_phi_values: tuple[str, ...] = ()
    workflow_summary: Optional[str] = None


@dataclass(frozen=True)
class WorklistItem:
    """One worklist item to stage, hand off for physical human commit, and verify."""

    item_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    portal_origin: str = ""
    workflow_summary: str = ""
    known_phi_values: tuple[str, ...] = ()
    commit_button_region: Optional[tuple[int, int, int, int]] = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    resolved_inputs: Mapping[str, Any] = field(default_factory=dict)
    resolutions: tuple[HumanResolutionInput, ...] = ()
    draft_frame_png: Optional[bytes] = None
    draft_url: Optional[str] = None


@dataclass(frozen=True)
class ItemStageOutcome:
    """Result returned by ``stage_fn(item)`` during draft staging."""

    staged: bool
    staged_fields: tuple[str, ...] = ()
    staged_bindings: Mapping[int, str] = field(default_factory=dict)
    control_labels: Mapping[int, str] = field(default_factory=dict)
    control_selectors: Mapping[int, str] = field(default_factory=dict)
    halt: Optional[FormHaltItem] = None
    pixel_halt: Optional[PixelHaltContext] = None
    attempted_commit_action: Optional[str] = None
    actions_performed: tuple[str, ...] = ()
    draft_frame_png: Optional[bytes] = None
    draft_url: Optional[str] = None
    detail: str = ""


@dataclass(frozen=True)
class CommitObservation:
    """Single poll observation from ``commit_observer(item)``."""

    state: CommitObserverState
    surface: SurfaceKind = SurfaceKind.DOM
    evidence_digest: str = ""
    confirmation_signal: str = ""
    post_commit_frame_png: Optional[bytes] = None
    observed_at_utc: str = ""


@dataclass(frozen=True)
class ReadbackVerification:
    """Post-sign read-back verification emitted by ``readback_verifier``."""

    verified: bool
    indeterminate: bool = False
    reason: str = ""
    evidence_digest: str = ""
    checked_fields: tuple[str, ...] = ()
    mismatched_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorklistItemReceipt:
    """Per-item zero-PHI outcome and optional SHA-256/Ed25519 signed receipt."""

    item_id: str
    item_id_hash: str
    status: ItemStatus
    surface: SurfaceKind
    batch_id: str
    draft_only: bool = True
    prepare_card_ids: tuple[str, ...] = ()
    commit_evidence_digest: str = ""
    readback_evidence_digest: str = ""
    checked_fields: tuple[str, ...] = ()
    receipt_sha256: str = ""
    signature_b64: str = ""
    signature_algorithm: str = ""
    key_id: str = ""
    public_key_b64: str = ""
    issued_at_utc: str = ""
    reason: str = ""

    def is_signed_verified(self) -> bool:
        """True only when this item has a verified commit with SHA-256 and Ed25519 proof."""
        return (
            self.status is ItemStatus.VERIFIED_COMMITTED
            and bool(self.receipt_sha256)
            and bool(self.signature_b64)
            and self.signature_algorithm == "Ed25519"
        )

    def signed_payload(self) -> dict[str, Any]:
        """Return the canonical zero-PHI payload covered by ``receipt_sha256`` and ``signature_b64``."""
        return {
            "schema": WORKLIST_ITEM_RECEIPT_SCHEMA,
            "batch_id": self.batch_id,
            "item_id_hash": self.item_id_hash,
            "status": self.status.value,
            "surface": self.surface.value,
            "draft_only": self.draft_only,
            "prepare_card_ids": list(self.prepare_card_ids),
            "commit_evidence_digest": self.commit_evidence_digest,
            "readback_evidence_digest": self.readback_evidence_digest,
            "checked_fields": list(self.checked_fields),
            "issued_at_utc": self.issued_at_utc,
        }


def verify_item_receipt(
    receipt: WorklistItemReceipt,
    *,
    public_key: Optional[Ed25519PublicKey] = None,
) -> bool:
    """Verify a minted ``WorklistItemReceipt`` SHA-256 digest and Ed25519 signature."""
    if not receipt.is_signed_verified():
        return False
    payload_bytes = _canonical_bytes(receipt.signed_payload())
    recomputed = _sha256_hex(payload_bytes)
    if not hmac.compare_digest(recomputed, receipt.receipt_sha256.strip().lower()):
        return False

    verify_key = public_key
    if verify_key is None:
        if not receipt.public_key_b64:
            return False
        try:
            verify_key = Ed25519PublicKey.from_public_bytes(
                base64.b64decode(receipt.public_key_b64)
            )
        except ValueError:
            return False

    try:
        sig_bytes = base64.b64decode(receipt.signature_b64)
    except ValueError:
        return False

    try:
        verify_key.verify(sig_bytes, payload_bytes)
    except InvalidSignature:
        return False
    return True


@dataclass(frozen=True)
class WorklistBatchResult:
    """Aggregated summary and receipts for a draft-to-commit worklist batch."""

    batch_id: str
    surface: SurfaceKind
    draft_only: bool
    total_items: int
    receipts: tuple[WorklistItemReceipt, ...]
    verified: int
    skipped: int
    reconciliation_required: int
    halted: int
    batch_halted: bool
    halt_reason: str
    unprocessed_item_ids: tuple[str, ...]
    leaf_digests: tuple[str, ...]
    batch_digest: str
    emitted_prepare_cards: tuple[dict[str, Any], ...] = ()

    @property
    def timed_out(self) -> int:
        return sum(
            1 for r in self.receipts if r.status is ItemStatus.TIMED_OUT_UNCOMMITTED
        )

    @property
    def counts(self) -> dict[str, int]:
        return {
            "verified": self.verified,
            "skipped": self.skipped,
            "reconciliation_required": self.reconciliation_required,
            "halted": self.halted,
        }

    def to_cohort_worklist_dict(self) -> dict[str, Any]:
        """Export a zero-PHI worklist dict directly readable by ``openadapt.cohort_receipt``."""
        exported_items: list[dict[str, Any]] = [
            {
                "item_id": receipt.item_id,
                "status": _COHORT_EXPORT_STATUS[receipt.status],
                "receipt_digest": receipt.receipt_sha256,
            }
            for receipt in self.receipts
        ]
        for pending_id in self.unprocessed_item_ids:
            exported_items.append(
                {
                    "item_id": pending_id,
                    "status": _COHORT_EXPORT_STATUS[ItemStatus.HALTED],
                    "receipt_digest": "",
                }
            )
        return {
            "schema": WORKLIST_BATCH_SCHEMA,
            "cohort_id": self.batch_id,
            "pagination_complete": (
                not self.batch_halted and len(self.unprocessed_item_ids) == 0
            ),
            "items": exported_items,
        }


def make_dom_commit_observer(
    read_state_fn: Callable[[WorklistItem], Mapping[str, Any]],
    *,
    expected_url_substring: Optional[str] = None,
    confirmation_events: Sequence[str] = ("sign", "signed", "commit", "committed"),
) -> Callable[[WorklistItem], CommitObservation]:
    """Build a read-only DOM commit observer polling URL transitions or sign events."""
    accepted_events = frozenset(evt.strip().lower() for evt in confirmation_events)

    def _observe(item: WorklistItem) -> CommitObservation:
        state = read_state_fn(item)
        if state.get("skipped") is True:
            return CommitObservation(
                state=CommitObserverState.SKIPPED,
                surface=SurfaceKind.DOM,
                confirmation_signal="dom_operator_skip",
                observed_at_utc=_utc_now_iso(),
            )
        if state.get("aborted") is True:
            return CommitObservation(
                state=CommitObserverState.ABORTED,
                surface=SurfaceKind.DOM,
                confirmation_signal="dom_operator_abort",
                observed_at_utc=_utc_now_iso(),
            )

        current_url = str(state.get("url") or "")
        event_name = str(state.get("event") or "").strip().lower()
        url_matched = bool(
            expected_url_substring and expected_url_substring in current_url
        )
        url_transitioned = bool(
            item.draft_url and current_url and current_url != item.draft_url
        )
        event_matched = bool(event_name and event_name in accepted_events)

        if event_matched or url_matched or (url_transitioned and state.get("signed")):
            evidence = {
                "signal": "dom_event" if event_matched else "dom_url_transition",
                "url_sha256": _sha256_hex(current_url.encode("utf-8")),
                "event": event_name,
            }
            return CommitObservation(
                state=CommitObserverState.COMMITTED,
                surface=SurfaceKind.DOM,
                evidence_digest=_sha256_hex(_canonical_bytes(evidence)),
                confirmation_signal=evidence["signal"],
                observed_at_utc=_utc_now_iso(),
            )
        return CommitObservation(
            state=CommitObserverState.WAITING,
            surface=SurfaceKind.DOM,
            observed_at_utc=_utc_now_iso(),
        )

    return _observe


def make_pixel_commit_observer(
    capture_frame_fn: Callable[[WorklistItem], bytes],
    *,
    ocr_fn: Optional[Callable[[bytes], Sequence[OcrWord]]] = None,
    confirmation_phrases: Sequence[str] = (
        "signed",
        "committed",
        "submitted",
        "saved",
        "record signed",
    ),
    skip_phrases: Sequence[str] = ("skipped", "item skipped"),
    min_area_px: int = 400,
) -> Callable[[WorklistItem], CommitObservation]:
    """Build a read-only Canvas/RDP/Citrix pixel+OCR commit observer.

    Detects when the human operator physically clicks Sign/Commit by confirming
    a visual transition from ``item.draft_frame_png`` (when available) and
    matching a confirmation phrase via local OCR. Emits only a SHA-256 frame
    digest (never raw OCR text) in the observation.
    """
    normalized_confirm = tuple(p.strip().casefold() for p in confirmation_phrases if p)
    normalized_skip = tuple(p.strip().casefold() for p in skip_phrases if p)

    def _run_ocr(png_bytes: bytes) -> str:
        if ocr_fn is not None:
            words = ocr_fn(png_bytes)
            return " ".join(w.text for w in words).casefold()
        from openadapt_flow.vision.ocr import ocr as local_ocr

        extracted = local_ocr(png_bytes)
        return " ".join(entry.text for entry in extracted).casefold()

    def _observe(item: WorklistItem) -> CommitObservation:
        current_png = capture_frame_fn(item)
        if not current_png:
            return CommitObservation(
                state=CommitObserverState.WAITING,
                surface=SurfaceKind.PIXEL,
                observed_at_utc=_utc_now_iso(),
            )

        if item.draft_frame_png is not None:
            popup_box = diff_popup_region(
                item.draft_frame_png,
                current_png,
                min_area_px=min_area_px,
            )
            if popup_box is None:
                return CommitObservation(
                    state=CommitObserverState.WAITING,
                    surface=SurfaceKind.PIXEL,
                    observed_at_utc=_utc_now_iso(),
                )

        ocr_text = _run_ocr(current_png)
        for phrase in normalized_skip:
            if phrase in ocr_text:
                return CommitObservation(
                    state=CommitObserverState.SKIPPED,
                    surface=SurfaceKind.PIXEL,
                    evidence_digest=_sha256_hex(current_png),
                    confirmation_signal="pixel_ocr_skip",
                    post_commit_frame_png=current_png,
                    observed_at_utc=_utc_now_iso(),
                )

        for phrase in normalized_confirm:
            if phrase in ocr_text:
                return CommitObservation(
                    state=CommitObserverState.COMMITTED,
                    surface=SurfaceKind.PIXEL,
                    evidence_digest=_sha256_hex(current_png),
                    confirmation_signal="pixel_ocr_confirmation",
                    post_commit_frame_png=current_png,
                    observed_at_utc=_utc_now_iso(),
                )

        return CommitObservation(
            state=CommitObserverState.WAITING,
            surface=SurfaceKind.PIXEL,
            observed_at_utc=_utc_now_iso(),
        )

    return _observe


def _invoke_with_arity(fn: Callable[..., Any], *args: Any) -> Any:
    """Invoke ``fn`` with 1 or 2 positional arguments based on its signature."""
    sig = inspect.signature(fn)
    positional = 0
    has_varargs = False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            has_varargs = True
        elif param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
    if has_varargs or positional >= len(args):
        return fn(*args)
    return fn(*args[:positional])


def _validate_stage_outcome_draft_only(outcome: ItemStageOutcome) -> None:
    """Refuse any stage outcome that reports or requests a direct commit action."""
    if outcome.attempted_commit_action and outcome.attempted_commit_action.strip():
        raise CommitActionRefusedError(
            outcome.attempted_commit_action.strip(),
            detail="stage outcome attempted a direct commit action",
        )
    for action_label in outcome.actions_performed:
        assert_draft_only_action(action_label)


class WorklistDraftToCommitRunner:
    """Interactive worklist runner enforcing draft-only staging and physical human commit."""

    def __init__(
        self,
        *,
        stage_fn: Callable[[WorklistItem], ItemStageOutcome],
        commit_observer: Callable[[WorklistItem], CommitObservation],
        readback_verifier: Callable[..., ReadbackVerification],
        prepare_resolver: Optional[
            Callable[..., HumanResolutionInput | Mapping[str, Any] | None]
        ] = None,
        backend: Any = None,
        surface_kind: Optional[SurfaceKind] = None,
        draft_only: bool = True,
        signing_key: Optional[Ed25519PrivateKey] = None,
        ocr_fn: Optional[Callable[[bytes], Sequence[OcrWord]]] = None,
        commit_timeout_s: float = 300.0,
        commit_poll_interval_s: float = 0.25,
        max_prepare_rounds: int = 5,
        on_prepare_reject: PrepareRejectPolicy = PrepareRejectPolicy.STOP_BATCH,
        halt_on_timeout: bool = True,
        on_status_change: Optional[Callable[[str, ItemStatus, str], None]] = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if draft_only is not True:
            raise CommitActionRefusedError(
                "draft_only=False",
                detail="automatic commit is forbidden by construction",
            )
        if commit_timeout_s < 0:
            raise ValueError("commit_timeout_s must be non-negative.")
        if commit_poll_interval_s < 0:
            raise ValueError("commit_poll_interval_s must be non-negative.")
        if max_prepare_rounds < 1:
            raise ValueError("max_prepare_rounds must be at least 1.")

        self._draft_only: Literal[True] = True
        self._stage_fn = stage_fn
        self._commit_observer = commit_observer
        self._readback_verifier = readback_verifier
        self._prepare_resolver = prepare_resolver
        self._backend = backend
        self._surface_kind = (
            surface_kind if surface_kind is not None else detect_surface_kind(backend)
        )
        self._signing_key = signing_key or Ed25519PrivateKey.generate()
        self._public_key = self._signing_key.public_key()
        self._fingerprint, self._key_id, self._public_key_b64 = _public_key_metadata(
            self._public_key
        )
        self._ocr_fn = ocr_fn
        self._commit_timeout_s = float(commit_timeout_s)
        self._commit_poll_interval_s = float(commit_poll_interval_s)
        self._max_prepare_rounds = int(max_prepare_rounds)
        self._on_prepare_reject = on_prepare_reject
        self._halt_on_timeout = bool(halt_on_timeout)
        self._on_status_change = on_status_change
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn

    @property
    def draft_only(self) -> Literal[True]:
        return self._draft_only

    @property
    def surface_kind(self) -> SurfaceKind:
        return self._surface_kind

    @property
    def public_key(self) -> Ed25519PublicKey:
        return self._public_key

    @property
    def key_id(self) -> str:
        return self._key_id

    def guarded_backend(
        self,
        *,
        item: Optional[WorklistItem] = None,
    ) -> DraftOnlyBackendProxy:
        """Return a draft-only proxy over the configured backend for ``item``."""
        if self._backend is None:
            raise ValueError("No backend configured on WorklistDraftToCommitRunner.")
        regions: list[tuple[int, int, int, int]] = []
        if item is not None and item.commit_button_region is not None:
            regions.append(item.commit_button_region)
        return DraftOnlyBackendProxy(self._backend, forbidden_regions=regions)

    def _emit_status(self, item_id: str, status: ItemStatus, detail: str = "") -> None:
        if self._on_status_change is not None:
            self._on_status_change(item_id, status, detail)

    def _build_prepare_card(
        self,
        item: WorklistItem,
        outcome: ItemStageOutcome,
    ) -> tuple[dict[str, Any], FormHaltItem]:
        if outcome.pixel_halt is not None:
            pixel_ctx = outcome.pixel_halt
            origin = (pixel_ctx.portal_origin or item.portal_origin).strip()
            if not origin:
                origin = "https://local.pixel-surface"
            combined_phi = tuple(item.known_phi_values) + tuple(
                pixel_ctx.known_phi_values
            )
            card = extract_pixel_prepare_card(
                before_png=pixel_ctx.before_png,
                after_png=pixel_ctx.after_png,
                portal_origin=origin,
                field_label=pixel_ctx.field_label,
                card_id=pixel_ctx.card_id,
                ocr_fn=self._ocr_fn,
                known_phi_values=combined_phi,
                staged_bindings=(
                    pixel_ctx.staged_bindings or outcome.staged_bindings or None
                ),
                workflow_summary=pixel_ctx.workflow_summary or item.workflow_summary,
            )
            halt_item = pixel_prepare_card_to_form_halt(card)
            assert_prepare_card_zero_phi(card)
            return card, halt_item

        if outcome.halt is None:
            raise ValueError("Cannot build PrepareCard without a halt context.")

        origin = item.portal_origin.strip() or "https://local.dom-surface"
        card = form_halt_to_prepare_card(
            outcome.halt,
            portal_origin=origin,
            staged_bindings=outcome.staged_bindings or None,
            control_labels=outcome.control_labels or None,
            control_selectors=outcome.control_selectors or None,
            workflow_summary=item.workflow_summary or None,
            office_name=str(item.metadata.get("office_name") or "") or None,
            portal_name=str(item.metadata.get("portal_name") or "") or None,
        )
        assert_prepare_card_zero_phi(card)
        return card, outcome.halt

    def _make_unverified_receipt(
        self,
        *,
        batch_id: str,
        item: WorklistItem,
        status: ItemStatus,
        prepare_card_ids: Sequence[str],
        reason: str,
        commit_evidence_digest: str = "",
        readback_evidence_digest: str = "",
        checked_fields: Sequence[str] = (),
    ) -> WorklistItemReceipt:
        return WorklistItemReceipt(
            item_id=item.item_id,
            item_id_hash=_sha256_hex(item.item_id.encode("utf-8")),
            status=status,
            surface=self._surface_kind,
            batch_id=batch_id,
            draft_only=True,
            prepare_card_ids=tuple(prepare_card_ids),
            commit_evidence_digest=commit_evidence_digest,
            readback_evidence_digest=readback_evidence_digest,
            checked_fields=tuple(checked_fields),
            receipt_sha256="",
            signature_b64="",
            signature_algorithm="",
            key_id="",
            public_key_b64="",
            issued_at_utc=_utc_now_iso(),
            reason=reason,
        )

    def _mint_verified_receipt(
        self,
        *,
        batch_id: str,
        item: WorklistItem,
        prepare_card_ids: Sequence[str],
        commit_obs: CommitObservation,
        readback: ReadbackVerification,
    ) -> WorklistItemReceipt:
        issued_at = _utc_now_iso()
        item_id_hash = _sha256_hex(item.item_id.encode("utf-8"))
        unsigned = WorklistItemReceipt(
            item_id=item.item_id,
            item_id_hash=item_id_hash,
            status=ItemStatus.VERIFIED_COMMITTED,
            surface=self._surface_kind,
            batch_id=batch_id,
            draft_only=True,
            prepare_card_ids=tuple(prepare_card_ids),
            commit_evidence_digest=commit_obs.evidence_digest,
            readback_evidence_digest=readback.evidence_digest,
            checked_fields=tuple(readback.checked_fields),
            issued_at_utc=issued_at,
        )
        payload_bytes = _canonical_bytes(unsigned.signed_payload())
        receipt_sha256 = _sha256_hex(payload_bytes)
        sig_bytes = self._signing_key.sign(payload_bytes)
        sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
        return dataclasses.replace(
            unsigned,
            receipt_sha256=receipt_sha256,
            signature_b64=sig_b64,
            signature_algorithm="Ed25519",
            key_id=self._key_id,
            public_key_b64=self._public_key_b64,
        )

    def _stage_with_prepare_loop(
        self,
        batch_id: str,
        item: WorklistItem,
        emitted_cards: list[dict[str, Any]],
    ) -> tuple[
        Optional[WorklistItem],
        Optional[ItemStageOutcome],
        list[str],
        Optional[WorklistItemReceipt],
        bool,
    ]:
        current_item = item
        prepare_card_ids: list[str] = []

        for _round in range(self._max_prepare_rounds):
            self._emit_status(current_item.item_id, ItemStatus.STAGING, "staging_draft")
            try:
                outcome = self._stage_fn(current_item)
                _validate_stage_outcome_draft_only(outcome)
            except CommitActionRefusedError as exc:
                reason = f"draft_only_commit_refused: {exc.action}"
                self._emit_status(current_item.item_id, ItemStatus.HALTED, reason)
                receipt = self._make_unverified_receipt(
                    batch_id=batch_id,
                    item=current_item,
                    status=ItemStatus.HALTED,
                    prepare_card_ids=prepare_card_ids,
                    reason=reason,
                )
                return None, None, prepare_card_ids, receipt, True

            if outcome.halt is not None or outcome.pixel_halt is not None:
                self._emit_status(
                    current_item.item_id,
                    ItemStatus.AWAITING_PREPARE_RESOLUTION,
                    "prepare_card_pause",
                )
                card, halt_item = self._build_prepare_card(current_item, outcome)
                prepare_card_ids.append(str(card["card_id"]))
                emitted_cards.append(card)

                if self._prepare_resolver is None:
                    reason = "prepare_resolver_not_configured"
                    self._emit_status(current_item.item_id, ItemStatus.HALTED, reason)
                    receipt = self._make_unverified_receipt(
                        batch_id=batch_id,
                        item=current_item,
                        status=ItemStatus.HALTED,
                        prepare_card_ids=prepare_card_ids,
                        reason=reason,
                    )
                    return None, None, prepare_card_ids, receipt, True

                raw_resolution = _invoke_with_arity(
                    self._prepare_resolver, card, halt_item
                )
                if raw_resolution is None:
                    reason = "prepare_resolution_missing"
                    self._emit_status(current_item.item_id, ItemStatus.HALTED, reason)
                    receipt = self._make_unverified_receipt(
                        batch_id=batch_id,
                        item=current_item,
                        status=ItemStatus.HALTED,
                        prepare_card_ids=prepare_card_ids,
                        reason=reason,
                    )
                    return None, None, prepare_card_ids, receipt, True

                rejection_mode = ""
                if isinstance(raw_resolution, HumanResolutionInput):
                    decision = raw_resolution
                elif isinstance(raw_resolution, Mapping):
                    rejection_mode = str(
                        raw_resolution.get("rejection_mode") or ""
                    ).strip()
                    decision = prepare_resolution_to_human_input(
                        halt_item, raw_resolution
                    )
                else:
                    raise TypeError(
                        "prepare_resolver must return HumanResolutionInput, Mapping, or None."
                    )

                if decision.action in {
                    HumanDecisionAction.ABORT_RUN,
                    HumanDecisionAction.ESCALATE_TO_OWNER,
                }:
                    skip_requested = (
                        rejection_mode == PrepareRejectPolicy.SKIP_ITEM.value
                        or self._on_prepare_reject is PrepareRejectPolicy.SKIP_ITEM
                    )
                    if skip_requested:
                        reason = decision.note or "prepare_rejected_skip"
                        self._emit_status(
                            current_item.item_id, ItemStatus.SKIPPED, reason
                        )
                        receipt = self._make_unverified_receipt(
                            batch_id=batch_id,
                            item=current_item,
                            status=ItemStatus.SKIPPED,
                            prepare_card_ids=prepare_card_ids,
                            reason=reason,
                        )
                        return None, None, prepare_card_ids, receipt, False
                    reason = decision.note or "prepare_rejected_abort"
                    self._emit_status(current_item.item_id, ItemStatus.HALTED, reason)
                    receipt = self._make_unverified_receipt(
                        batch_id=batch_id,
                        item=current_item,
                        status=ItemStatus.HALTED,
                        prepare_card_ids=prepare_card_ids,
                        reason=reason,
                    )
                    return None, None, prepare_card_ids, receipt, True

                updated_inputs = dict(current_item.resolved_inputs)
                if decision.provided_value is not None:
                    updated_inputs[halt_item.halt_id] = decision.provided_value
                    if halt_item.field_label:
                        updated_inputs[halt_item.field_label] = decision.provided_value
                    if halt_item.control_id:
                        updated_inputs[halt_item.control_id] = decision.provided_value
                    if halt_item.dossier_key:
                        updated_inputs[halt_item.dossier_key] = decision.provided_value
                current_item = dataclasses.replace(
                    current_item,
                    resolved_inputs=updated_inputs,
                    resolutions=(*current_item.resolutions, decision),
                )
                continue

            if outcome.staged:
                draft_png = outcome.draft_frame_png
                if (
                    draft_png is None
                    and self._surface_kind is SurfaceKind.PIXEL
                    and self._backend is not None
                    and callable(getattr(self._backend, "screenshot", None))
                ):
                    draft_png = self._backend.screenshot()
                current_item = dataclasses.replace(
                    current_item,
                    draft_frame_png=draft_png,
                    draft_url=outcome.draft_url,
                )
                return current_item, outcome, prepare_card_ids, None, False

            reason = outcome.detail or "staging_did_not_complete"
            self._emit_status(current_item.item_id, ItemStatus.HALTED, reason)
            receipt = self._make_unverified_receipt(
                batch_id=batch_id,
                item=current_item,
                status=ItemStatus.HALTED,
                prepare_card_ids=prepare_card_ids,
                reason=reason,
            )
            return None, None, prepare_card_ids, receipt, True

        reason = "max_prepare_rounds_exceeded"
        self._emit_status(current_item.item_id, ItemStatus.HALTED, reason)
        receipt = self._make_unverified_receipt(
            batch_id=batch_id,
            item=current_item,
            status=ItemStatus.HALTED,
            prepare_card_ids=prepare_card_ids,
            reason=reason,
        )
        return None, None, prepare_card_ids, receipt, True

    def _await_human_commit(
        self,
        item: WorklistItem,
    ) -> Optional[CommitObservation]:
        self._emit_status(
            item.item_id, ItemStatus.AWAITING_HUMAN_COMMIT, "awaiting_physical_commit"
        )
        deadline = self._clock_fn() + self._commit_timeout_s
        while True:
            obs = self._commit_observer(item)
            if obs.state is not CommitObserverState.WAITING:
                return obs
            remaining = deadline - self._clock_fn()
            if remaining <= 0:
                return None
            sleep_duration = min(self._commit_poll_interval_s, remaining)
            if sleep_duration > 0:
                self._sleep_fn(sleep_duration)

    def run_batch(
        self,
        items: Sequence[WorklistItem],
        *,
        batch_id: Optional[str] = None,
    ) -> WorklistBatchResult:
        """Execute a worklist batch through draft staging, human commit, and read-back."""
        resolved_batch_id = (
            batch_id.strip()
            if batch_id and batch_id.strip()
            else f"batch_{_sha256_hex('|'.join(i.item_id for i in items).encode('utf-8'))[:12]}"
        )
        receipts: list[WorklistItemReceipt] = []
        emitted_cards: list[dict[str, Any]] = []
        unprocessed: list[str] = []
        batch_halted = False
        halt_reason = ""

        for item in items:
            if batch_halted:
                unprocessed.append(item.item_id)
                continue

            (
                staged_item,
                _stage_outcome,
                prepare_card_ids,
                terminal_receipt,
                should_halt,
            ) = self._stage_with_prepare_loop(resolved_batch_id, item, emitted_cards)

            if terminal_receipt is not None or staged_item is None:
                if terminal_receipt is not None:
                    receipts.append(terminal_receipt)
                if should_halt:
                    batch_halted = True
                    halt_reason = (
                        terminal_receipt.reason
                        if terminal_receipt is not None
                        else "staging_halted"
                    )
                continue

            commit_obs = self._await_human_commit(staged_item)
            if commit_obs is None:
                reason = f"commit_timeout_after_{self._commit_timeout_s:g}s"
                self._emit_status(
                    staged_item.item_id, ItemStatus.TIMED_OUT_UNCOMMITTED, reason
                )
                receipts.append(
                    self._make_unverified_receipt(
                        batch_id=resolved_batch_id,
                        item=staged_item,
                        status=ItemStatus.TIMED_OUT_UNCOMMITTED,
                        prepare_card_ids=prepare_card_ids,
                        reason=reason,
                    )
                )
                if self._halt_on_timeout:
                    batch_halted = True
                    halt_reason = reason
                continue

            if commit_obs.state is CommitObserverState.SKIPPED:
                reason = commit_obs.confirmation_signal or "operator_skipped"
                self._emit_status(staged_item.item_id, ItemStatus.SKIPPED, reason)
                receipts.append(
                    self._make_unverified_receipt(
                        batch_id=resolved_batch_id,
                        item=staged_item,
                        status=ItemStatus.SKIPPED,
                        prepare_card_ids=prepare_card_ids,
                        reason=reason,
                        commit_evidence_digest=commit_obs.evidence_digest,
                    )
                )
                continue

            if commit_obs.state is CommitObserverState.ABORTED:
                reason = commit_obs.confirmation_signal or "operator_aborted"
                self._emit_status(staged_item.item_id, ItemStatus.HALTED, reason)
                receipts.append(
                    self._make_unverified_receipt(
                        batch_id=resolved_batch_id,
                        item=staged_item,
                        status=ItemStatus.HALTED,
                        prepare_card_ids=prepare_card_ids,
                        reason=reason,
                        commit_evidence_digest=commit_obs.evidence_digest,
                    )
                )
                batch_halted = True
                halt_reason = reason
                continue

            readback = _invoke_with_arity(
                self._readback_verifier, staged_item, commit_obs
            )
            readback_ok = (
                readback.verified is True
                and not readback.indeterminate
                and len(readback.mismatched_fields) == 0
            )
            if readback_ok:
                verified_receipt = self._mint_verified_receipt(
                    batch_id=resolved_batch_id,
                    item=staged_item,
                    prepare_card_ids=prepare_card_ids,
                    commit_obs=commit_obs,
                    readback=readback,
                )
                receipts.append(verified_receipt)
                self._emit_status(
                    staged_item.item_id,
                    ItemStatus.VERIFIED_COMMITTED,
                    verified_receipt.receipt_sha256,
                )
                continue

            reason = readback.reason or (
                "readback_indeterminate"
                if readback.indeterminate
                else "readback_mismatch"
            )
            self._emit_status(
                staged_item.item_id, ItemStatus.RECONCILIATION_REQUIRED, reason
            )
            receipts.append(
                self._make_unverified_receipt(
                    batch_id=resolved_batch_id,
                    item=staged_item,
                    status=ItemStatus.RECONCILIATION_REQUIRED,
                    prepare_card_ids=prepare_card_ids,
                    reason=reason,
                    commit_evidence_digest=commit_obs.evidence_digest,
                    readback_evidence_digest=readback.evidence_digest,
                    checked_fields=readback.checked_fields,
                )
            )
            batch_halted = True
            halt_reason = reason

        verified_count = sum(
            1 for r in receipts if r.status is ItemStatus.VERIFIED_COMMITTED
        )
        skipped_count = sum(1 for r in receipts if r.status is ItemStatus.SKIPPED)
        reconciliation_count = sum(
            1 for r in receipts if r.status is ItemStatus.RECONCILIATION_REQUIRED
        )
        halted_count = sum(
            1
            for r in receipts
            if r.status in {ItemStatus.HALTED, ItemStatus.TIMED_OUT_UNCOMMITTED}
        )

        leaf_digests = [
            compute_cohort_leaf_digest(r.item_id, r.status, r.receipt_sha256)
            for r in receipts
        ]
        for pending_id in unprocessed:
            leaf_digests.append(
                compute_cohort_leaf_digest(pending_id, ItemStatus.HALTED, "")
            )
        batch_digest = compute_cohort_merkle_root(leaf_digests)

        return WorklistBatchResult(
            batch_id=resolved_batch_id,
            surface=self._surface_kind,
            draft_only=True,
            total_items=len(items),
            receipts=tuple(receipts),
            verified=verified_count,
            skipped=skipped_count,
            reconciliation_required=reconciliation_count,
            halted=halted_count,
            batch_halted=batch_halted,
            halt_reason=halt_reason,
            unprocessed_item_ids=tuple(unprocessed),
            leaf_digests=tuple(leaf_digests),
            batch_digest=batch_digest,
            emitted_prepare_cards=tuple(emitted_cards),
        )


__all__ = [
    "WORKLIST_BATCH_SCHEMA",
    "WORKLIST_ITEM_RECEIPT_SCHEMA",
    "CommitActionRefusedError",
    "CommitObservation",
    "CommitObserverState",
    "DraftOnlyBackendProxy",
    "ItemStageOutcome",
    "ItemStatus",
    "PixelHaltContext",
    "PrepareRejectPolicy",
    "ReadbackVerification",
    "SurfaceKind",
    "WorklistBatchResult",
    "WorklistDraftToCommitRunner",
    "WorklistItem",
    "WorklistItemReceipt",
    "assert_draft_only_action",
    "compute_cohort_leaf_digest",
    "compute_cohort_merkle_root",
    "detect_surface_kind",
    "is_forbidden_commit_action",
    "make_dom_commit_observer",
    "make_pixel_commit_observer",
    "verify_item_receipt",
]
