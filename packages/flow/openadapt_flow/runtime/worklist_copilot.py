"""Interactive worklist draft-to-commit co-pilot loop for DOM and pixel surfaces.

Runs a batch of worklist items across DOM backends and pixel/Canvas/RDP/Citrix
backends (``CanvasBrowserBackend``, ``RemoteDisplayBackend``,
``CitrixWorkspaceBackend``, or ``MixedCanvasDOMBackend``) under a draft-only
boundary:

1. **Stage Draft:** calls ``stage_fn(item, guarded_backend)`` to populate
   fields into the portal or remote-display draft. ``guarded_backend`` is a
   :class:`DraftOnlyBackendProxy` that refuses commit-like labels and methods,
   submit keys, newlines in typed text, and pixel clicks outside the item's
   declared draft regions. The runner refuses ``draft_only=False`` at
   construction and halts any stage outcome that reports a commit action.
   The proxy guards the calls that go through it. A ``stage_fn`` that closes
   over the raw backend, or that takes only ``item``, is outside its reach, so
   the guarantee that nothing is committed without a person rests on the steps
   below: a physical commit seen by the observer and a read-back of the
   system of record.
2. **PrepareCard Exception Pause:** when staging hits an ungrounded choice or
   modal halt, builds a zero-PHI ``PrepareCard`` (via
   :mod:`openadapt_flow.cloud_prepare_bridge` for DOM halts or
   :mod:`openadapt_flow.pixel_prepare_card` for pixel/Canvas/Citrix halts),
   waits for operator resolution, and resumes staging (or skips/stops cleanly
   if rejected).
3. **Await Physical Human Commit:** transitions to ``AWAITING_HUMAN_COMMIT``
   and polls ``commit_observer(item)`` until the physician or operator
   physically clicks ``Sign``/``Commit``, skips the item, or times out. A
   timeout is ``UNKNOWN_TIMEOUT``: the operator may still sign late, so the
   runner never claims nothing was written, and it stops the batch rather than
   stage another draft while this one is unresolved.
4. **Post-Sign Read-Back and Receipt Minting:** runs ``readback_verifier(item)``
   after the human's physical commit. A signed per-item SHA-256/Ed25519
   receipt (``VERIFIED_COMMITTED``) is minted only when the read-back
   confirms the record identity (item id or record key), names at least one
   checked field, reports no mismatch, and both the commit and read-back
   evidence digests are present. Anything else, including an exception from
   the observer or verifier, is ``RECONCILIATION_REQUIRED`` and stops the
   batch with every receipt minted so far kept.
5. **Journal:** every item outcome is kept in memory and, when ``journal_path``
   is set, appended to a JSONL journal before the next item is staged. A
   rerun replays items already ``VERIFIED_COMMITTED`` without staging them
   again, and stops at any item whose outcome is unresolved.
6. **Batch Summary:** returns a :class:`WorklistBatchResult` with per-item
   receipts, status counts, and a zero-PHI SHA-256 Merkle batch digest
   compatible with :mod:`openadapt.cohort_receipt`. Items are named by a keyed
   HMAC reference, never by the raw ``item_id``, so a record number used as an
   ``item_id`` stays out of every exported or signed value.

Receipts are signed with the ``signing_key`` the caller injects; it must be a
persistent key whose public half verifiers pin. :func:`verify_item_receipt`
never trusts the public key embedded in a receipt.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import inspect
import json
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional, Sequence, Union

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

WORKLIST_ITEM_RECEIPT_SCHEMA = "openadapt.worklist-item-receipt/v2"
WORKLIST_BATCH_SCHEMA = "openadapt.worklist-copilot-batch/v1"
WORKLIST_JOURNAL_SCHEMA = "openadapt.worklist-copilot-journal/v1"

_PIXEL_BACKEND_CLASS_NAMES = frozenset(
    {
        "CanvasBrowserBackend",
        "RemoteDisplayBackend",
        "CitrixWorkspaceBackend",
        "FreeRDPBackend",
    }
)

# Whole-word tokens that name a commit-like control or method. A label is
# split on non-alphanumerics and camelCase, so "Sign&Close", "e-signature",
# "approve_and_sign" and "clickSubmit" are all caught while "Assignment" and
# "Signal" are not.
_COMMIT_TOKENS = frozenset(
    {
        "sign",
        "signature",
        "esign",
        "esignature",
        "submit",
        "commit",
        "finalize",
        "finalise",
        "attest",
        "accept",
        "save",
        "send",
        "ok",
        "okay",
        "approve",
        "complete",
        "confirm",
        "transmit",
    }
)

# Read-only backend attributes the proxy passes through. Anything else must be
# named in ``allowed_methods`` (and still may not be commit-like).
_PASSTHROUGH_ATTRIBUTES = frozenset(
    {"screenshot", "current_url", "page_url", "active_mode", "viewport_size"}
)

# Keys the proxy forwards by default. Enter, Return and Space activate a
# focused Sign/Submit control, so they are refused even when allow-listed.
_DEFAULT_ALLOWED_KEYS = frozenset(
    {
        "tab",
        "shift+tab",
        "up",
        "down",
        "left",
        "right",
        "arrowup",
        "arrowdown",
        "arrowleft",
        "arrowright",
        "home",
        "end",
        "pageup",
        "pagedown",
        "backspace",
        "delete",
        "escape",
        "esc",
        "ctrl+a",
        "control+a",
        "cmd+a",
        "meta+a",
    }
)
_SUBMIT_KEY_PARTS = frozenset(
    {"enter", "return", "kpenter", "kp_enter", "numpadenter", "space", "\n", "\r"}
)

_WORD_RE = re.compile(r"[0-9a-z]+")
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")

# A confirmation phrase preceded (within two words) by one of these, or
# followed by "draft", does not count: "Not submitted", "isn't signed",
# "pending signed copy", "Signed draft".
_NEGATING_WORDS = frozenset(
    {
        "not",
        "no",
        "never",
        "un",
        "non",
        "pending",
        "awaiting",
        "without",
        "unable",
        "failed",
        "cannot",
        "t",
        "yet",
    }
)
_DEFAULT_DRAFT_STATE_PHRASES = (
    "unsigned",
    "unsaved",
    "uncommitted",
    "unsubmitted",
    "unconfirmed",
    "not signed",
    "not submitted",
    "not saved",
    "not committed",
    "signature required",
    "signature pending",
    "pending signature",
    "awaiting signature",
)

# The pixel observer reads only the region that changed since the draft frame.
# A changed region containing any of these is not a completed commit, so the
# observer keeps waiting:
# - a question mark ("Are you sure this should be signed?");
# - modal, future or conditional wording ("Note will be signed by Dr A",
#   "Note to be signed by attending", "Help: once signed the note is locked");
# - history wording ("Signed by Dr B on 11/02 (previous visit)");
# - a control label ("Confirm", "Cancel", "OK", "Sign"), which marks a dialog
#   that still waits for a click.
_PENDING_CONTEXT_WORDS = frozenset(
    {
        "should",
        "will",
        "would",
        "shall",
        "could",
        "can",
        "may",
        "might",
        "must",
        "once",
        "if",
        "when",
        "until",
        "unless",
        "please",
        "help",
        "tip",
        "hint",
    }
)
_PENDING_CONTEXT_PHRASES = (
    ("to", "be"),
    ("are", "you", "sure"),
    ("about", "to"),
    ("going", "to"),
    ("ready", "to"),
    ("ready", "for"),
)
_HISTORY_CONTEXT_WORDS = frozenset(
    {
        "previous",
        "previously",
        "prior",
        "older",
        "earlier",
        "history",
        "historical",
        "last",
        "past",
    }
)
# A person's title next to the phrase names a signer, which is how history
# rows read ("Dr B signed note", "Signed: Dr B", "Signed (Dr B)").
_PERSON_TITLE_WORDS = frozenset(
    {
        "dr",
        "doctor",
        "md",
        "rn",
        "np",
        "pa",
        "mr",
        "mrs",
        "ms",
        "mx",
        "prof",
        "nurse",
        "attending",
        "physician",
        "provider",
        "resident",
        "clinician",
        "user",
    }
)
_CONTROL_LABEL_WORDS = frozenset(
    {
        "confirm",
        "cancel",
        "ok",
        "okay",
        "sign",
        "esign",
        "submit",
        "commit",
        "approve",
        "attest",
        "yes",
        "continue",
        "proceed",
    }
)
# Slack, in pixels, when deciding that an OCR box lies inside the changed region.
_REGION_TOLERANCE_PX = 4

# Structural history checks. A keyword list cannot name every way a list row
# says "signed earlier", so the observer also waits on shapes that a fresh
# confirmation banner, toast or dialog does not have:
#
# These checks look at everything that changed on the frame, not only the
# largest changed cluster that ``diff_popup_region`` picks. In a plain list
# without row stripes, a scroll changes each row separately, so the largest
# cluster is one row and only the whole-frame view shows a scroll.
#
# - More than this fraction of the frame changed (counted in 8x8 blocks), or
#   the chosen region alone is larger: a scroll, a page redraw or a new view,
#   not a confirmation appearing. A toast or banner on a desktop frame covers
#   a few percent of it, a small modal under 15%; 30% leaves room for a banner
#   on a small 640x400 remote frame (about 20%) and still refuses a scrolled
#   list or chart panel.
# - More than this many changed text lines anywhere on the frame, counting
#   only OCR lines that contain changed pixels: list-shaped (rows that moved).
#   A confirmation reads as one line, or a title and one detail line. The
#   chosen region is held to the same limit.
# - More than one changed cluster of at least ``min_area_px``, or more than
#   this many changed clusters of any size: the confirmation is not the only
#   thing that changed, so the observer cannot tell which change answers the
#   sign. A blinking caret and a ticking clock are two small clusters; a
#   scrolled list is one cluster per row.
# - A region that carries a date or time, a month or weekday, a relative-day
#   word, a person's title or "by <name>" reads like a history row ("Signed by
#   Dr B on 11/02", "Note signed 11/02", "Dr B signed note"), so it waits too.
#   A real confirmation that happens to show a signer or a timestamp waits as
#   well; the runner reports that as UNKNOWN_TIMEOUT, never as a commit.
_MAX_REGION_FRAME_FRACTION = 0.30
_MAX_REGION_TEXT_LINES = 2
_MAX_SIGNIFICANT_CLUSTERS = 1
_MAX_CHANGED_CLUSTERS = 3
_CHANGE_BLOCK_PX = 8
_CHANGE_PIXEL_THRESHOLD = 18
_DATE_TIME_RE = re.compile(
    r"\d{1,4}\s*[/.\-]\s*\d{1,2}(?:\s*[/.\-]\s*\d{1,4})?"  # 11/02, 2026-11-02
    r"|\d{1,2}\s*:\s*\d{2}"  # 14:02
    r"|\b\d{1,2}\s*(?:am|pm)\b"  # 2pm
    r"|\b(?:19|20)\d{2}\b"  # 2026
    r"|\b\d+\s*(?:s|sec|secs|m|min|mins|h|hr|hrs|d|day|days|w|wk|wks|week|weeks"
    r"|mo|mos|month|months|y|yr|yrs|year|years)\b"  # 3h, 2d, 2 wk
    r"|\b\d{1,2}\s*(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)\s*\d{1,2}\b"
    r"|\b\d{1,2}\s+\d{1,2}\b"  # 11 02
    r"|\bwk\b|\bweek\b"
)
_DATE_WORDS = frozenset(
    {
        "today",
        "yesterday",
        "tomorrow",
        "tonight",
        "recently",
        "recent",
        "ago",
        "earlier",
        "yesterdays",
        "morning",
        "afternoon",
        "evening",
        "overnight",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "mon",
        "tue",
        "tues",
        "wed",
        "thu",
        "thur",
        "thurs",
        "fri",
        "sat",
        "sun",
        "january",
        "february",
        "march",
        "april",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
        "jan",
        "feb",
        "mar",
        "apr",
        "jun",
        "jul",
        "aug",
        "sep",
        "sept",
        "oct",
        "nov",
        "dec",
    }
)
# OCR splits long words ("Yeste rday's"), so these are also looked for in the
# region text with the spaces removed. Short words ("mon", "ago", "prior") are
# left out: inside other words ("common", "Chicago", "priority") they would
# refuse ordinary confirmations.
_SPLIT_SAFE_HISTORY_WORDS = tuple(
    sorted(
        w for w in _DATE_WORDS | _HISTORY_CONTEXT_WORDS if len(w) >= 6 and w != "recent"
    )
)
# Characters OCR may return for a question mark. Some fold to "?" under NFKC
# ("？", "﹖"); others do not ("⸮", "¿", the Greek question mark), so map all.
_QUESTION_MARKS = frozenset(
    "?\uff1f\ufe56\ufe16\u2e2e\u00bf\u037e\u061f\u055e"
    "\u1367\u2047\u2048\u2049\u203d\u2753\u2754\u2370"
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


class _CallbackFailedError(RuntimeError):
    """A caller-supplied callback raised; carries only the stage and type name."""

    def __init__(self, stage: str, error_type: str) -> None:
        self.stage = stage
        self.error_type = error_type
        super().__init__(f"{stage} raised {error_type}")


class ItemStatus(str, Enum):
    """Lifecycle status for one item in a draft-to-commit worklist batch."""

    PENDING = "pending"
    STAGING = "staging"
    AWAITING_PREPARE_RESOLUTION = "awaiting_prepare_resolution"
    AWAITING_HUMAN_COMMIT = "awaiting_human_commit"
    VERIFIED_COMMITTED = "verified_committed"
    SKIPPED = "skipped"
    UNKNOWN_TIMEOUT = "unknown_timeout"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    HALTED = "halted"


# A journaled item in one of these states may have been written by a person;
# the runner will not stage it again until the operator releases it.
_UNRESOLVED_STATUSES = frozenset(
    {
        ItemStatus.AWAITING_HUMAN_COMMIT,
        ItemStatus.UNKNOWN_TIMEOUT,
        ItemStatus.RECONCILIATION_REQUIRED,
    }
)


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
    ItemStatus.UNKNOWN_TIMEOUT: "reconciliation_required",
    ItemStatus.HALTED: "halted_for_human",
    ItemStatus.PENDING: "halted_for_human",
    ItemStatus.STAGING: "halted_for_human",
    ItemStatus.AWAITING_PREPARE_RESOLUTION: "halted_for_human",
    ItemStatus.AWAITING_HUMAN_COMMIT: "reconciliation_required",
}

_COHORT_EXPORT_STATUS: dict[ItemStatus, str] = {
    ItemStatus.VERIFIED_COMMITTED: "committed",
    ItemStatus.SKIPPED: "skipped",
    ItemStatus.RECONCILIATION_REQUIRED: "reconciliation_required",
    ItemStatus.UNKNOWN_TIMEOUT: "reconciliation_required",
    ItemStatus.HALTED: "halted",
    ItemStatus.PENDING: "halted",
    ItemStatus.STAGING: "halted",
    ItemStatus.AWAITING_PREPARE_RESOLUTION: "halted",
    ItemStatus.AWAITING_HUMAN_COMMIT: "reconciliation_required",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_bytes(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")


def _same_text(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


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


def ed25519_key_id(public_key: Ed25519PublicKey) -> str:
    """Return the ``key_id`` a receipt signed by ``public_key`` carries."""
    return _public_key_metadata(public_key)[1]


def compute_cohort_leaf_digest(
    item_id: str,
    status: ItemStatus,
    receipt_digest: str,
) -> str:
    """Compute a zero-PHI SHA-256 leaf digest matching ``openadapt.cohort_receipt``.

    ``item_id`` is the exported item reference (the keyed ``item_ref``), the
    same string :meth:`WorklistBatchResult.to_cohort_worklist_dict` exports.
    """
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


def _label_tokens(label: str) -> list[str]:
    spaced = _CAMEL_RE.sub(r"\1 \2", label)
    return _WORD_RE.findall(spaced.casefold())


def is_forbidden_commit_action(action_label: str) -> bool:
    """Return True when ``action_label`` names a commit-like control or method.

    Matches whole words (and joined pairs such as ``e`` + ``sign``) against
    sign, signature, submit, commit, finalize, attest, accept, save, send, OK,
    approve, complete, confirm and transmit. ``Save Draft`` and ``Save as
    Draft`` are the one exception: saving a draft is the staging step itself.
    """
    tokens = _label_tokens(action_label)
    for idx, token in enumerate(tokens):
        joined = token + tokens[idx + 1] if idx + 1 < len(tokens) else ""
        if token not in _COMMIT_TOKENS and joined not in _COMMIT_TOKENS:
            continue
        if token == "save":
            following = tokens[idx + 1 : idx + 3]
            if following[:1] == ["draft"] or following == ["as", "draft"]:
                continue
        return True
    return False


def assert_draft_only_action(action_label: str) -> None:
    """Refuse any action label that names a commit-like control."""
    if is_forbidden_commit_action(action_label):
        raise CommitActionRefusedError(action_label)


def _normalize_key(key: str) -> str:
    if key in ("\n", "\r"):
        return key
    return key.strip().casefold().replace(" ", "")


Region = tuple[int, int, int, int]


def _in_region(x: int, y: int, region: Region) -> bool:
    rx, ry, rw, rh = region
    return rx <= x < rx + rw and ry <= y < ry + rh


class DraftOnlyBackendProxy:
    """Wrapper around a DOM or pixel backend that refuses commit-like actions.

    Refuses, before the backend sees the call:

    - ``click_control``/``click_button`` with a commit-like label (see
      :func:`is_forbidden_commit_action`);
    - any backend method whose name is commit-like, and any method that is not
      read-only or listed in ``allowed_methods``;
    - ``press`` of Enter, Return or Space (in any combination) and of any key
      outside the default navigation keys plus ``allowed_keys``;
    - ``type_text`` containing a newline or carriage return;
    - ``click(x, y)`` inside a ``forbidden_regions`` box, and, unless
      ``allow_unlisted_clicks`` is set, any click outside
      ``allowed_click_regions``.

    The raw backend is held in a closure, not an attribute, so
    ``proxy._backend`` and other private names raise ``AttributeError``.
    Python cannot make that airtight against code that goes looking for the
    closure; the proxy stops accidental and casual bypass, and the
    physical-commit observer and read-back carry the guarantee.
    """

    __slots__ = (
        "_dispatch",
        "_read",
        "_surface_kind",
        "_forbidden_regions",
        "_allowed_click_regions",
        "_allow_unlisted_clicks",
        "_allowed_keys",
        "_allowed_methods",
        "_action_log",
    )

    def __init__(
        self,
        backend: Any,
        *,
        forbidden_regions: Sequence[Region] = (),
        allowed_click_regions: Sequence[Region] = (),
        allow_unlisted_clicks: bool = False,
        allowed_keys: Sequence[str] = (),
        allowed_methods: Sequence[str] = (),
    ) -> None:
        def _dispatch(name: str, *args: Any, **kwargs: Any) -> Any:
            if is_forbidden_commit_action(name):
                raise CommitActionRefusedError(
                    name, detail="backend method is blocked by draft-only proxy"
                )
            return getattr(backend, name)(*args, **kwargs)

        def _read(name: str) -> Any:
            if name not in _PASSTHROUGH_ATTRIBUTES:
                raise AttributeError(name)
            return getattr(backend, name)

        setter = object.__setattr__
        setter(self, "_dispatch", _dispatch)
        setter(self, "_read", _read)
        setter(self, "_surface_kind", detect_surface_kind(backend))
        setter(self, "_forbidden_regions", tuple(forbidden_regions))
        setter(self, "_allowed_click_regions", tuple(allowed_click_regions))
        setter(self, "_allow_unlisted_clicks", bool(allow_unlisted_clicks))
        setter(
            self,
            "_allowed_keys",
            _DEFAULT_ALLOWED_KEYS | {_normalize_key(k) for k in allowed_keys},
        )
        setter(self, "_allowed_methods", frozenset(allowed_methods))
        setter(self, "_action_log", [])

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("DraftOnlyBackendProxy is read-only.")

    @property
    def draft_only(self) -> Literal[True]:
        return True

    @property
    def surface_kind(self) -> SurfaceKind:
        return self._surface_kind

    @property
    def action_log(self) -> tuple[str, ...]:
        """Actions forwarded to the backend, in order (labels and keys only)."""
        return tuple(self._action_log)

    def _check_point(self, x: int, y: int) -> None:
        for region in self._forbidden_regions:
            if _in_region(x, y, region):
                raise CommitActionRefusedError(
                    f"click({x},{y})",
                    detail="coordinates fall inside the forbidden commit button region",
                )
        if any(_in_region(x, y, region) for region in self._allowed_click_regions):
            return
        if self._allow_unlisted_clicks:
            return
        raise CommitActionRefusedError(
            f"click({x},{y})",
            detail="pixel click is outside every allowed draft region",
        )

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        self._check_point(int(x), int(y))
        self._action_log.append(f"click:{int(x)},{int(y)}")
        self._dispatch("click", int(x), int(y), double=double)

    def click_control(self, label: str, *args: Any, **kwargs: Any) -> Any:
        assert_draft_only_action(label)
        self._action_log.append(f"click_control:{label}")
        return self._dispatch("click_control", label, *args, **kwargs)

    def click_button(self, label: str, *args: Any, **kwargs: Any) -> Any:
        assert_draft_only_action(label)
        self._action_log.append(f"click_button:{label}")
        return self._dispatch("click_button", label, *args, **kwargs)

    def screenshot(self) -> bytes:
        result: bytes = self._dispatch("screenshot")
        return result

    def type_text(self, text: str) -> None:
        if "\n" in text or "\r" in text:
            raise CommitActionRefusedError(
                "type_text(newline)",
                detail="a newline submits the focused form",
            )
        self._action_log.append("type_text")
        self._dispatch("type_text", text)

    def press(self, key: str) -> None:
        normalized = _normalize_key(key)
        parts = set(normalized.split("+")) | {normalized}
        if parts & _SUBMIT_KEY_PARTS:
            raise CommitActionRefusedError(
                f"press({key!r})",
                detail="Enter, Return and Space activate the focused control",
            )
        if normalized not in self._allowed_keys:
            raise CommitActionRefusedError(
                f"press({key!r})",
                detail="key is not in the draft-only key allow-list",
            )
        self._action_log.append(f"press:{normalized}")
        self._dispatch("press", key)

    def scroll(self, dx: int, dy: int) -> None:
        self._action_log.append("scroll")
        self._dispatch("scroll", dx, dy)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(
                f"{name!r} is not exposed by DraftOnlyBackendProxy; "
                "the raw backend is not reachable through the proxy."
            )
        if is_forbidden_commit_action(name):
            raise CommitActionRefusedError(
                name,
                detail="backend method is blocked by draft-only proxy",
            )
        if name in _PASSTHROUGH_ATTRIBUTES:
            return self._read(name)
        if name in self._allowed_methods:
            dispatch = self._dispatch
            log = self._action_log

            def _call(*args: Any, **kwargs: Any) -> Any:
                log.append(f"method:{name}")
                return dispatch(name, *args, **kwargs)

            return _call
        raise CommitActionRefusedError(
            name,
            detail="backend method is not on the draft-only allow-list",
        )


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
    """One worklist item to stage, hand off for physical human commit, and verify.

    ``item_id`` and ``record_key`` stay local: receipts and exports carry only
    keyed HMAC digests of them. ``draft_click_regions`` lists the pixel boxes
    the guarded backend may click while staging this item.
    """

    item_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    portal_origin: str = ""
    workflow_summary: str = ""
    known_phi_values: tuple[str, ...] = ()
    commit_button_region: Optional[Region] = None
    draft_click_regions: tuple[Region, ...] = ()
    record_key: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    resolved_inputs: Mapping[str, Any] = field(default_factory=dict)
    resolutions: tuple[HumanResolutionInput, ...] = ()
    draft_frame_png: Optional[bytes] = None
    draft_url: Optional[str] = None


@dataclass(frozen=True)
class ItemStageOutcome:
    """Result returned by ``stage_fn(item, guarded_backend)`` during draft staging."""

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
    """Post-sign read-back verification emitted by ``readback_verifier``.

    ``confirmed_item_id`` and ``confirmed_record_key`` are the identity values
    the verifier read back from the system of record for the row it checked.
    The runner compares them with the item; at least one must be present and
    match before a ``VERIFIED_COMMITTED`` receipt is minted.
    """

    verified: bool
    indeterminate: bool = False
    reason: str = ""
    evidence_digest: str = ""
    checked_fields: tuple[str, ...] = ()
    mismatched_fields: tuple[str, ...] = ()
    confirmed_item_id: str = ""
    confirmed_record_key: str = ""


@dataclass(frozen=True)
class WorklistItemReceipt:
    """Per-item zero-PHI outcome and optional SHA-256/Ed25519 signed receipt.

    ``item_ref`` and ``item_id_hash`` are keyed HMAC digests of the local
    ``item_id``; ``record_key_hash`` likewise for the record key when the
    read-back confirmed it. ``identity_basis`` names which identities the
    read-back confirmed.
    """

    item_ref: str
    item_id_hash: str
    status: ItemStatus
    surface: SurfaceKind
    batch_id: str
    draft_only: bool = True
    prepare_card_ids: tuple[str, ...] = ()
    commit_evidence_digest: str = ""
    readback_evidence_digest: str = ""
    checked_fields: tuple[str, ...] = ()
    identity_basis: tuple[str, ...] = ()
    record_key_hash: str = ""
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
            "item_ref": self.item_ref,
            "item_id_hash": self.item_id_hash,
            "status": self.status.value,
            "surface": self.surface.value,
            "draft_only": self.draft_only,
            "prepare_card_ids": list(self.prepare_card_ids),
            "commit_evidence_digest": self.commit_evidence_digest,
            "readback_evidence_digest": self.readback_evidence_digest,
            "checked_fields": list(self.checked_fields),
            "identity_basis": list(self.identity_basis),
            "record_key_hash": self.record_key_hash,
            "key_id": self.key_id,
            "issued_at_utc": self.issued_at_utc,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize every field (zero-PHI) for the journal."""
        data = dataclasses.asdict(self)
        data["status"] = self.status.value
        data["surface"] = self.surface.value
        for key in ("prepare_card_ids", "checked_fields", "identity_basis"):
            data[key] = list(data[key])
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorklistItemReceipt:
        """Rebuild a receipt written by :meth:`to_dict`."""
        names = {f.name for f in dataclasses.fields(cls)}
        values: dict[str, Any] = {k: v for k, v in data.items() if k in names}
        values["status"] = ItemStatus(values["status"])
        values["surface"] = SurfaceKind(values["surface"])
        for key in ("prepare_card_ids", "checked_fields", "identity_basis"):
            values[key] = tuple(values.get(key) or ())
        return cls(**values)


def verify_item_receipt(
    receipt: WorklistItemReceipt,
    *,
    public_key: Optional[Ed25519PublicKey] = None,
    trusted_keys: Optional[Mapping[str, Ed25519PublicKey]] = None,
) -> bool:
    """Verify a ``WorklistItemReceipt`` against a pinned Ed25519 public key.

    The caller must pin the signer: pass ``public_key`` or a ``trusted_keys``
    registry mapping ``key_id`` to public key. The ``public_key_b64`` embedded
    in the receipt is never used to verify, so a receipt signed by any other
    key is rejected. Returns False with no pinned key, an unknown ``key_id``,
    an embedded key that disagrees with the pinned one, a digest mismatch, or
    a bad signature.
    """
    if not receipt.is_signed_verified():
        return False

    verify_key: Optional[Ed25519PublicKey] = public_key
    if verify_key is None and trusted_keys is not None:
        verify_key = trusted_keys.get(receipt.key_id)
    if verify_key is None:
        return False

    _fingerprint, pinned_key_id, pinned_b64 = _public_key_metadata(verify_key)
    if not _same_text(receipt.key_id, pinned_key_id):
        return False
    if receipt.public_key_b64 and not _same_text(receipt.public_key_b64, pinned_b64):
        return False

    payload_bytes = _canonical_bytes(receipt.signed_payload())
    recomputed = _sha256_hex(payload_bytes)
    if not hmac.compare_digest(recomputed, receipt.receipt_sha256.strip().lower()):
        return False

    try:
        sig_bytes = base64.b64decode(receipt.signature_b64, validate=True)
    except ValueError:
        return False

    try:
        verify_key.verify(sig_bytes, payload_bytes)
    except InvalidSignature:
        return False
    return True


@dataclass(frozen=True)
class WorklistBatchResult:
    """Aggregated summary and receipts for a draft-to-commit worklist batch.

    Every item is named by its keyed ``item_ref``; ``unprocessed_item_refs``
    lists the items the batch did not reach. ``reconciliation_required``
    counts ``UNKNOWN_TIMEOUT`` items too.
    """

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
    unprocessed_item_refs: tuple[str, ...]
    leaf_digests: tuple[str, ...]
    batch_digest: str
    emitted_prepare_cards: tuple[dict[str, Any], ...] = ()
    replayed_item_refs: tuple[str, ...] = ()

    @property
    def timed_out(self) -> int:
        return sum(1 for r in self.receipts if r.status is ItemStatus.UNKNOWN_TIMEOUT)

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
                "item_id": receipt.item_ref,
                "status": _COHORT_EXPORT_STATUS[receipt.status],
                "receipt_digest": receipt.receipt_sha256,
            }
            for receipt in self.receipts
        ]
        for pending_ref in self.unprocessed_item_refs:
            exported_items.append(
                {
                    "item_id": pending_ref,
                    "status": _COHORT_EXPORT_STATUS[ItemStatus.HALTED],
                    "receipt_digest": "",
                }
            )
        return {
            "schema": WORKLIST_BATCH_SCHEMA,
            "cohort_id": self.batch_id,
            "pagination_complete": (
                not self.batch_halted and len(self.unprocessed_item_refs) == 0
            ),
            "items": exported_items,
        }


def _url_without_fragment(url: str) -> str:
    return url.split("#", 1)[0]


def make_dom_commit_observer(
    read_state_fn: Callable[[WorklistItem], Mapping[str, Any]],
    *,
    expected_url_substring: Optional[str] = None,
    confirmation_events: Sequence[str] = ("signed", "committed"),
) -> Callable[[WorklistItem], CommitObservation]:
    """Build a read-only DOM commit observer.

    Reports ``COMMITTED`` only after the page has navigated away from
    ``item.draft_url`` (fragment ignored) and one of these holds: a
    confirmation event, ``state["signed"] is True``, or
    ``expected_url_substring`` appears in the new URL and not in the draft
    URL. A substring the draft URL already contains cannot tell a commit from
    the draft. Raises ``ValueError`` when ``item.draft_url`` is missing,
    because no transition can be observed; the runner turns that into
    ``RECONCILIATION_REQUIRED``.
    """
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
        if not item.draft_url:
            raise ValueError(
                "make_dom_commit_observer needs item.draft_url to observe a "
                "transition away from the draft."
            )

        waiting = CommitObservation(
            state=CommitObserverState.WAITING,
            surface=SurfaceKind.DOM,
            observed_at_utc=_utc_now_iso(),
        )
        current_url = str(state.get("url") or "")
        draft_url = _url_without_fragment(item.draft_url)
        if not current_url or _url_without_fragment(current_url) == draft_url:
            return waiting

        event_name = str(state.get("event") or "").strip().lower()
        event_matched = bool(event_name) and event_name in accepted_events
        url_matched = bool(
            expected_url_substring
            and expected_url_substring in current_url
            and expected_url_substring not in draft_url
        )
        signed_flag = state.get("signed") is True
        if not (event_matched or url_matched or signed_flag):
            return waiting

        evidence = {
            "signal": "dom_event" if event_matched else "dom_url_transition",
            "draft_url_sha256": _sha256_hex(draft_url.encode("utf-8")),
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

    return _observe


def _phrase_tokens(phrases: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    return tuple(
        tuple(_WORD_RE.findall(p.casefold())) for p in phrases if p and p.strip()
    )


def _contains_phrase(tokens: Sequence[str], phrase: Sequence[str]) -> bool:
    width = len(phrase)
    if width == 0:
        return False
    return any(
        tuple(tokens[idx : idx + width]) == tuple(phrase)
        for idx in range(len(tokens) - width + 1)
    )


def _contains_affirmed_phrase(tokens: Sequence[str], phrase: Sequence[str]) -> bool:
    """True when ``phrase`` occurs as whole words with no negation around it."""
    width = len(phrase)
    if width == 0:
        return False
    for idx in range(len(tokens) - width + 1):
        if tuple(tokens[idx : idx + width]) != tuple(phrase):
            continue
        before = tokens[max(0, idx - 2) : idx]
        after = tokens[idx + width : idx + width + 1]
        if _NEGATING_WORDS.intersection(before) or after == ["draft"]:
            continue
        return True
    return False


def _box_inside(box: Region, region: Region, tolerance: int) -> bool:
    """True when ``box`` has an area and lies inside ``region`` (with slack)."""
    x, y, w, h = box
    rx, ry, rw, rh = region
    if w <= 0 or h <= 0:
        return False
    return (
        x >= rx - tolerance
        and y >= ry - tolerance
        and x + w <= rx + rw + tolerance
        and y + h <= ry + rh + tolerance
    )


def _normalize_ocr_text(text: str) -> str:
    """Map every question-mark variant to "?", then fold the text to NFKC."""
    marked = "".join("?" if ch in _QUESTION_MARKS else ch for ch in text)
    return unicodedata.normalize("NFKC", marked)


def _count_text_lines(boxes: Sequence[Region]) -> int:
    """Count text lines by grouping boxes whose vertical centers line up."""
    centers: list[tuple[float, float]] = []
    for _x, y, _w, h in sorted(boxes, key=lambda b: b[1] + b[3] / 2):
        center = y + h / 2
        if centers and abs(center - centers[-1][0]) <= max(h, centers[-1][1]) / 2:
            continue
        centers.append((center, float(h)))
    return len(centers)


def _region_reads_as_pending(region_text: str, region_tokens: Sequence[str]) -> bool:
    """True when the changed region reads as a prompt, a hint or history.

    ``region_text`` must already be normalized with :func:`_normalize_ocr_text`.
    """
    if "?" in region_text:
        return True
    words = set(region_tokens)
    if words & (
        _PENDING_CONTEXT_WORDS
        | _HISTORY_CONTEXT_WORDS
        | _CONTROL_LABEL_WORDS
        | _DATE_WORDS
        | _PERSON_TITLE_WORDS
    ):
        return True
    if any(_contains_phrase(region_tokens, p) for p in _PENDING_CONTEXT_PHRASES):
        return True
    if _DATE_TIME_RE.search(region_text.casefold()):
        return True
    squashed = "".join(region_tokens)
    if any(word in squashed for word in _SPLIT_SAFE_HISTORY_WORDS):
        return True
    # "by <name>": a signer named next to the phrase is how history rows read.
    return any(
        tok == "by" and idx + 1 < len(region_tokens)
        for idx, tok in enumerate(region_tokens)
    )


@dataclass(frozen=True)
class _FrameChange:
    """Where a frame changed: every changed cluster, not only the largest."""

    changed_fraction: float
    cluster_boxes: tuple[Region, ...]
    mask: Any  # numpy bool array, True where a pixel changed

    def touches(self, box: Region) -> bool:
        """True when any pixel inside ``box`` changed."""
        x, y, w, h = box
        height, width = self.mask.shape
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(width, x + w), min(height, y + h)
        if x1 <= x0 or y1 <= y0:
            return False
        return bool(self.mask[y0:y1, x0:x1].any())


def _frame_change(before_png: bytes, after_png: bytes) -> Optional[_FrameChange]:
    """Measure every change between two frames; ``None`` if sizes differ."""
    import io

    import numpy as np
    from PIL import Image

    with Image.open(io.BytesIO(before_png)) as before_img:
        before = np.asarray(before_img.convert("RGB"), dtype=np.int16)
    with Image.open(io.BytesIO(after_png)) as after_img:
        after = np.asarray(after_img.convert("RGB"), dtype=np.int16)
    if before.shape != after.shape or before.size == 0:
        return None
    mask = np.abs(after - before).max(axis=2) >= _CHANGE_PIXEL_THRESHOLD
    img_h, img_w = mask.shape
    block = _CHANGE_BLOCK_PX
    grid_h = (img_h + block - 1) // block
    grid_w = (img_w + block - 1) // block
    padded = np.pad(mask, ((0, grid_h * block - img_h), (0, grid_w * block - img_w)))
    active = padded.reshape(grid_h, block, grid_w, block).any(axis=(1, 3))
    changed_fraction = float(active.sum()) / float(grid_h * grid_w)

    visited = np.zeros_like(active)
    boxes: list[Region] = []
    for sy, sx in zip(*np.nonzero(active)):
        if visited[sy, sx]:
            continue
        visited[sy, sx] = True
        stack = [(int(sy), int(sx))]
        by0 = by1 = int(sy)
        bx0 = bx1 = int(sx)
        while stack:
            cy, cx = stack.pop()
            by0, by1 = min(by0, cy), max(by1, cy)
            bx0, bx1 = min(bx0, cx), max(bx1, cx)
            for ny in range(max(0, cy - 1), min(grid_h, cy + 2)):
                for nx in range(max(0, cx - 1), min(grid_w, cx + 2)):
                    if active[ny, nx] and not visited[ny, nx]:
                        visited[ny, nx] = True
                        stack.append((ny, nx))
        # Refine the cluster's block box to its changed pixels.
        py0, px0 = by0 * block, bx0 * block
        sub = mask[
            py0 : min(img_h, (by1 + 1) * block), px0 : min(img_w, (bx1 + 1) * block)
        ]
        rows = np.nonzero(sub.any(axis=1))[0]
        cols = np.nonzero(sub.any(axis=0))[0]
        boxes.append(
            (
                px0 + int(cols[0]),
                py0 + int(rows[0]),
                int(cols[-1] - cols[0]) + 1,
                int(rows[-1] - rows[0]) + 1,
            )
        )
    return _FrameChange(changed_fraction, tuple(boxes), mask)


def _change_reads_as_scroll_or_list(
    change: _FrameChange,
    popup_box: Region,
    frame_entries: Sequence[tuple[str, Region]],
    min_area_px: int,
) -> bool:
    """True when the whole-frame change is a scroll, a redraw or a list."""
    frame_area = change.mask.shape[0] * change.mask.shape[1]
    if change.changed_fraction > _MAX_REGION_FRAME_FRACTION:
        return True
    if popup_box[2] * popup_box[3] > _MAX_REGION_FRAME_FRACTION * frame_area:
        return True
    if len(change.cluster_boxes) > _MAX_CHANGED_CLUSTERS:
        return True
    significant = [b for b in change.cluster_boxes if b[2] * b[3] >= min_area_px]
    if len(significant) > _MAX_SIGNIFICANT_CLUSTERS:
        return True
    changed_lines = [
        box for text, box in frame_entries if text.strip() and change.touches(box)
    ]
    return _count_text_lines(changed_lines) > _MAX_REGION_TEXT_LINES


def make_pixel_commit_observer(
    capture_frame_fn: Callable[[WorklistItem], bytes],
    *,
    ocr_fn: Optional[Callable[[bytes], Sequence[OcrWord]]] = None,
    confirmation_phrases: Sequence[str] = (
        "signed",
        "committed",
        "submitted",
        "record signed",
    ),
    skip_phrases: Sequence[str] = ("skipped", "item skipped"),
    draft_state_phrases: Sequence[str] = _DEFAULT_DRAFT_STATE_PHRASES,
    min_area_px: int = 400,
) -> Callable[[WorklistItem], CommitObservation]:
    """Build a read-only Canvas/RDP/Citrix pixel+OCR commit observer.

    The observer reads only the region that changed between
    ``item.draft_frame_png`` and the current frame (``diff_popup_region``).
    ``ocr_fn`` is called with a whole frame and must return word boxes in that
    frame's coordinates; only words whose box lies inside the changed region
    count, and a word with no box never counts. The default local OCR reads
    the changed region alone.

    It reports ``COMMITTED`` only when all of these hold:

    - the frame changed, and the changed region is at least ``min_area_px``;
    - the change as a whole is not a scroll, a redraw or a list. These checks
      look at every changed pixel, not only the chosen region: at most 30% of
      the frame changed, at most two OCR lines contain changed pixels, there
      is one changed cluster of at least ``min_area_px`` and at most three
      changed clusters in all. So the confirmation must be the only real
      change on the frame;
    - no draft-state phrase ("Unsigned", "Not submitted", "Unsaved changes",
      ...) appears anywhere on the current frame;
    - the changed region has no question mark, no modal, future or
      conditional wording ("should", "will", "to be", "are you sure", "once",
      ...), no history wording ("previous", "prior", "last", ...) and no
      control label ("Confirm", "Cancel", "OK", "Sign", ...). Question-mark
      variants such as the fullwidth "？" count as question marks;
    - the changed region reads like a fresh confirmation, not a history row:
      at most two text lines, and no date, time, month, weekday,
      relative-day word ("yesterday", "recently", "ago", ...), person's
      title ("Dr", "RN", ...) or "by <name>";
    - a confirmation phrase appears in the changed region as whole words, with
      no negation in the two words before it and not followed by "draft";
    - that phrase is absent from the draft frame's OCR, so text that was
      already on screen (a history row, a "Signed in as" banner) never counts.

    ``SKIPPED`` needs the same evidence for a skip phrase. Anything uncertain
    stays ``WAITING``; the runner turns a wait that outlives its timeout into
    ``UNKNOWN_TIMEOUT``, never a commit. "Assigned" does not match "signed".
    Raises ``ValueError`` when ``item.draft_frame_png`` is missing, because no
    frame change can be observed. Emits only SHA-256 digests (never raw OCR
    text) in the observation.

    A ``COMMITTED`` observation is not a receipt: the runner still needs the
    caller's read-back of the system of record to confirm the record identity
    and the checked fields before it mints ``VERIFIED_COMMITTED``.
    """
    confirm_tokens = _phrase_tokens(confirmation_phrases)
    skip_tokens = _phrase_tokens(skip_phrases)
    draft_tokens = _phrase_tokens(draft_state_phrases)

    def _run_ocr(
        png_bytes: bytes, region: Optional[Region] = None
    ) -> list[tuple[str, Region]]:
        """Return ``(text, box)`` pairs, limited to ``region`` when given."""
        if ocr_fn is not None:
            entries = [
                (w.text, (int(w.x), int(w.y), int(w.width), int(w.height)))
                for w in ocr_fn(png_bytes)
            ]
        else:
            from openadapt_flow.vision.ocr import ocr as local_ocr

            entries = []
            for line in local_ocr(png_bytes, region=region):
                lx, ly, lw, lh = line.region
                entries.append((line.text, (int(lx), int(ly), int(lw), int(lh))))
        if region is None:
            return entries
        return [
            (text, box)
            for text, box in entries
            if _box_inside(box, region, _REGION_TOLERANCE_PX)
        ]

    def _tokens(entries: Sequence[tuple[str, Region]]) -> list[str]:
        text = _normalize_ocr_text(" ".join(t for t, _ in entries))
        return _WORD_RE.findall(text.casefold())

    def _new_phrase(
        phrases: Sequence[Sequence[str]],
        region_tokens: Sequence[str],
        draft_frame_tokens: Sequence[str],
    ) -> bool:
        # Every phrase the region matches must be new: "Record signed" is not
        # new when the draft frame already said "Signed in as Dr A".
        matched = [p for p in phrases if _contains_affirmed_phrase(region_tokens, p)]
        return bool(matched) and not any(
            _contains_phrase(draft_frame_tokens, phrase) for phrase in matched
        )

    def _observe(item: WorklistItem) -> CommitObservation:
        if item.draft_frame_png is None:
            raise ValueError(
                "make_pixel_commit_observer needs item.draft_frame_png to observe "
                "a frame change from the draft."
            )
        waiting = CommitObservation(
            state=CommitObserverState.WAITING,
            surface=SurfaceKind.PIXEL,
            observed_at_utc=_utc_now_iso(),
        )
        current_png = capture_frame_fn(item)
        if not current_png or current_png == item.draft_frame_png:
            return waiting
        popup_box = diff_popup_region(
            item.draft_frame_png,
            current_png,
            min_area_px=min_area_px,
        )
        if popup_box is None:
            return waiting
        change = _frame_change(item.draft_frame_png, current_png)
        if change is None:
            return waiting

        frame_entries = _run_ocr(current_png)
        frame_tokens = _tokens(frame_entries)
        if any(_contains_phrase(frame_tokens, phrase) for phrase in draft_tokens):
            return waiting
        if _change_reads_as_scroll_or_list(
            change, popup_box, frame_entries, min_area_px
        ):
            return waiting

        region_entries = _run_ocr(current_png, popup_box)
        region_text = _normalize_ocr_text(" ".join(t for t, _ in region_entries))
        region_tokens = _tokens(region_entries)
        if not region_tokens or _region_reads_as_pending(region_text, region_tokens):
            return waiting
        region_lines = _count_text_lines([box for _, box in region_entries])
        if region_lines > _MAX_REGION_TEXT_LINES:
            return waiting
        draft_frame_tokens = _tokens(_run_ocr(item.draft_frame_png))

        if _new_phrase(skip_tokens, region_tokens, draft_frame_tokens):
            return CommitObservation(
                state=CommitObserverState.SKIPPED,
                surface=SurfaceKind.PIXEL,
                evidence_digest=_sha256_hex(current_png),
                confirmation_signal="pixel_ocr_skip",
                post_commit_frame_png=current_png,
                observed_at_utc=_utc_now_iso(),
            )

        if _new_phrase(confirm_tokens, region_tokens, draft_frame_tokens):
            evidence = {
                "draft_frame_sha256": _sha256_hex(item.draft_frame_png),
                "frame_sha256": _sha256_hex(current_png),
                "changed_region": list(popup_box),
                "basis": "new_phrase_in_changed_region",
            }
            return CommitObservation(
                state=CommitObserverState.COMMITTED,
                surface=SurfaceKind.PIXEL,
                evidence_digest=_sha256_hex(_canonical_bytes(evidence)),
                confirmation_signal="pixel_ocr_confirmation",
                post_commit_frame_png=current_png,
                observed_at_utc=_utc_now_iso(),
            )
        return waiting

    return _observe


def _invoke_with_arity(fn: Callable[..., Any], *args: Any) -> Any:
    """Invoke ``fn`` with as many leading positional arguments as it accepts."""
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


def _call_guarded(stage: str, fn: Callable[..., Any], *args: Any) -> Any:
    """Call a caller-supplied callback; any error becomes ``_CallbackFailedError``.

    ``CommitActionRefusedError`` passes through unchanged. The exception
    message is dropped because it may carry PHI; only its type is kept.
    """
    try:
        return _invoke_with_arity(fn, *args)
    except CommitActionRefusedError:
        raise
    except Exception as exc:
        raise _CallbackFailedError(stage, type(exc).__name__) from exc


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
    """Interactive worklist runner enforcing draft-only staging and physical human commit.

    ``signing_key`` is required and must be persistent: verifiers pin its
    public key (see :func:`verify_item_receipt`), so a per-process key would
    leave receipts unverifiable once the process exits. ``identity_key`` keys
    the HMAC that names items in receipts and exports; it is required with
    ``journal_path`` so a rerun recognizes journaled items, and a random key
    is used otherwise.
    """

    def __init__(
        self,
        *,
        stage_fn: Callable[..., ItemStageOutcome],
        commit_observer: Callable[[WorklistItem], CommitObservation],
        readback_verifier: Callable[..., ReadbackVerification],
        signing_key: Optional[Ed25519PrivateKey] = None,
        prepare_resolver: Optional[
            Callable[..., HumanResolutionInput | Mapping[str, Any] | None]
        ] = None,
        backend: Any = None,
        surface_kind: Optional[SurfaceKind] = None,
        draft_only: bool = True,
        identity_key: Optional[bytes] = None,
        journal_path: Optional[Union[str, Path]] = None,
        allow_unlisted_clicks: bool = False,
        ocr_fn: Optional[Callable[[bytes], Sequence[OcrWord]]] = None,
        commit_timeout_s: float = 300.0,
        commit_poll_interval_s: float = 0.25,
        max_prepare_rounds: int = 5,
        on_prepare_reject: PrepareRejectPolicy = PrepareRejectPolicy.STOP_BATCH,
        on_status_change: Optional[Callable[[str, ItemStatus, str], None]] = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if draft_only is not True:
            raise CommitActionRefusedError(
                "draft_only=False",
                detail="automatic commit is forbidden by construction",
            )
        if signing_key is None:
            raise ValueError(
                "signing_key is required: inject a persistent Ed25519 key whose "
                "public key verifiers pin; receipts from an ephemeral key cannot "
                "be verified after the process exits."
            )
        if journal_path is not None and not identity_key:
            raise ValueError(
                "journal_path requires a persistent identity_key so a rerun "
                "recognizes journaled items."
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
        self._signing_key = signing_key
        self._public_key = self._signing_key.public_key()
        self._fingerprint, self._key_id, self._public_key_b64 = _public_key_metadata(
            self._public_key
        )
        self._identity_key = identity_key or os.urandom(32)
        self._identity_key_id = hmac.new(
            self._identity_key, b"openadapt.worklist-identity-key-check", "sha256"
        ).hexdigest()[:16]
        self._allow_unlisted_clicks = bool(allow_unlisted_clicks)
        self._ocr_fn = ocr_fn
        self._commit_timeout_s = float(commit_timeout_s)
        self._commit_poll_interval_s = float(commit_poll_interval_s)
        self._max_prepare_rounds = int(max_prepare_rounds)
        self._on_prepare_reject = on_prepare_reject
        self._on_status_change = on_status_change
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn
        self._journal_path = Path(journal_path) if journal_path is not None else None
        self._journal: dict[str, dict[str, Any]] = {}
        if self._journal_path is not None and self._journal_path.exists():
            self._load_journal(self._journal_path)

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

    def _keyed_digest(self, label: str, value: str) -> str:
        message = label.encode("utf-8") + b"\x00" + value.encode("utf-8")
        return hmac.new(self._identity_key, message, "sha256").hexdigest()

    def item_id_hash(self, item_id: str) -> str:
        """Keyed HMAC-SHA256 of ``item_id`` (not reversible without the key)."""
        return self._keyed_digest("item_id", item_id)

    def item_ref(self, item_id: str) -> str:
        """Zero-PHI reference that names ``item_id`` in receipts and exports."""
        return f"item_{self.item_id_hash(item_id)[:24]}"

    def journal_status(self, item_id: str) -> Optional[ItemStatus]:
        """Latest journaled status for ``item_id``, or None when never recorded."""
        entry = self._journal.get(self.item_ref(item_id))
        return None if entry is None else ItemStatus(entry["status"])

    def guarded_backend(
        self,
        *,
        item: Optional[WorklistItem] = None,
    ) -> DraftOnlyBackendProxy:
        """Return a draft-only proxy over the configured backend for ``item``."""
        if self._backend is None:
            raise ValueError("No backend configured on WorklistDraftToCommitRunner.")
        forbidden: list[Region] = []
        allowed: tuple[Region, ...] = ()
        if item is not None:
            if item.commit_button_region is not None:
                forbidden.append(item.commit_button_region)
            allowed = item.draft_click_regions
        return DraftOnlyBackendProxy(
            self._backend,
            forbidden_regions=forbidden,
            allowed_click_regions=allowed,
            allow_unlisted_clicks=self._allow_unlisted_clicks,
        )

    def _load_journal(self, path: Path) -> None:
        with path.open("r", encoding="utf-8") as handle:
            for line_no, raw in enumerate(handle, start=1):
                if not raw.strip():
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"{path}:{line_no}: unreadable journal entry"
                    ) from exc
                if not isinstance(entry, dict):
                    raise ValueError(f"{path}:{line_no}: journal entry is not a dict")
                if entry.get("identity_key_id") != self._identity_key_id:
                    raise ValueError(
                        f"{path}:{line_no}: journal was written with a different "
                        "identity_key; refusing to match items against it."
                    )
                ItemStatus(entry["status"])
                self._journal[str(entry["item_ref"])] = entry

    def _record(
        self,
        item_ref: str,
        status: ItemStatus,
        receipt: Optional[WorklistItemReceipt] = None,
        note: str = "",
    ) -> None:
        entry: dict[str, Any] = {
            "schema": WORKLIST_JOURNAL_SCHEMA,
            "item_ref": item_ref,
            "status": status.value,
            "receipt": receipt.to_dict() if receipt is not None else None,
            "note": note,
            "identity_key_id": self._identity_key_id,
            "recorded_at_utc": _utc_now_iso(),
        }
        self._journal[item_ref] = entry
        if self._journal_path is None:
            return
        self._journal_path.parent.mkdir(parents=True, exist_ok=True)
        with self._journal_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def release_reconciliation(self, item_id: str, *, note: str = "") -> None:
        """Clear an unresolved item so the next run may stage it again.

        Call this only after confirming in the system of record that the item
        was not written. An item that was written should be removed from the
        worklist instead. A verified item cannot be released.
        """
        status = self.journal_status(item_id)
        if status is None or status not in _UNRESOLVED_STATUSES:
            raise ValueError("Only an unresolved journaled item can be released.")
        self._record(self.item_ref(item_id), ItemStatus.PENDING, note=note)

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
            item_ref=self.item_ref(item.item_id),
            item_id_hash=self.item_id_hash(item.item_id),
            status=status,
            surface=self._surface_kind,
            batch_id=batch_id,
            draft_only=True,
            prepare_card_ids=tuple(prepare_card_ids),
            commit_evidence_digest=commit_evidence_digest,
            readback_evidence_digest=readback_evidence_digest,
            checked_fields=tuple(checked_fields),
            issued_at_utc=_utc_now_iso(),
            reason=reason,
        )

    def _readback_gap(
        self,
        item: WorklistItem,
        commit_obs: CommitObservation,
        readback: ReadbackVerification,
    ) -> tuple[str, tuple[str, ...]]:
        """Return ``(reason, identity_basis)``; an empty reason means mint."""
        if readback.indeterminate:
            return readback.reason or "readback_indeterminate", ()
        if readback.verified is not True or readback.mismatched_fields:
            return readback.reason or "readback_mismatch", ()
        if not commit_obs.evidence_digest.strip():
            return "commit_evidence_digest_missing", ()
        if not readback.evidence_digest.strip():
            return "readback_evidence_digest_missing", ()
        if not readback.checked_fields:
            return "readback_checked_fields_missing", ()

        basis: list[str] = []
        if readback.confirmed_item_id:
            if not _same_text(readback.confirmed_item_id, item.item_id):
                return "readback_identity_mismatch:item_id", ()
            basis.append("item_id")
        if readback.confirmed_record_key:
            if not item.record_key or not _same_text(
                readback.confirmed_record_key, item.record_key
            ):
                return "readback_identity_mismatch:record_key", ()
            basis.append("record_key")
        if not basis:
            return "readback_identity_unconfirmed", ()
        return "", tuple(basis)

    def _mint_verified_receipt(
        self,
        *,
        batch_id: str,
        item: WorklistItem,
        prepare_card_ids: Sequence[str],
        commit_obs: CommitObservation,
        readback: ReadbackVerification,
        identity_basis: tuple[str, ...],
    ) -> WorklistItemReceipt:
        if not identity_basis or not readback.checked_fields:
            raise ValueError("Refusing to mint without confirmed identity and fields.")
        if not commit_obs.evidence_digest or not readback.evidence_digest:
            raise ValueError("Refusing to mint without commit and read-back evidence.")
        unsigned = WorklistItemReceipt(
            item_ref=self.item_ref(item.item_id),
            item_id_hash=self.item_id_hash(item.item_id),
            status=ItemStatus.VERIFIED_COMMITTED,
            surface=self._surface_kind,
            batch_id=batch_id,
            draft_only=True,
            prepare_card_ids=tuple(prepare_card_ids),
            commit_evidence_digest=commit_obs.evidence_digest,
            readback_evidence_digest=readback.evidence_digest,
            checked_fields=tuple(readback.checked_fields),
            identity_basis=identity_basis,
            record_key_hash=(
                self._keyed_digest("record_key", item.record_key)
                if "record_key" in identity_basis
                else ""
            ),
            key_id=self._key_id,
            issued_at_utc=_utc_now_iso(),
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

        def _halted(reason: str) -> WorklistItemReceipt:
            self._emit_status(current_item.item_id, ItemStatus.HALTED, reason)
            return self._make_unverified_receipt(
                batch_id=batch_id,
                item=current_item,
                status=ItemStatus.HALTED,
                prepare_card_ids=prepare_card_ids,
                reason=reason,
            )

        for _round in range(self._max_prepare_rounds):
            self._emit_status(current_item.item_id, ItemStatus.STAGING, "staging_draft")
            guarded = (
                self.guarded_backend(item=current_item)
                if self._backend is not None
                else None
            )
            try:
                outcome = _call_guarded(
                    "stage_fn", self._stage_fn, current_item, guarded
                )
                if not isinstance(outcome, ItemStageOutcome):
                    raise _CallbackFailedError("stage_fn", "invalid_return_type")
                _validate_stage_outcome_draft_only(outcome)
            except CommitActionRefusedError as exc:
                receipt = _halted(f"draft_only_commit_refused: {exc.action}")
                return None, None, prepare_card_ids, receipt, True
            except _CallbackFailedError as exc:
                receipt = _halted(f"{exc.stage}_error:{exc.error_type}")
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
                    receipt = _halted("prepare_resolver_not_configured")
                    return None, None, prepare_card_ids, receipt, True

                try:
                    raw_resolution = _call_guarded(
                        "prepare_resolver", self._prepare_resolver, card, halt_item
                    )
                except _CallbackFailedError as exc:
                    receipt = _halted(f"{exc.stage}_error:{exc.error_type}")
                    return None, None, prepare_card_ids, receipt, True
                if raw_resolution is None:
                    receipt = _halted("prepare_resolution_missing")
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
                    receipt = _halted(decision.note or "prepare_rejected_abort")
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

            receipt = _halted(outcome.detail or "staging_did_not_complete")
            return None, None, prepare_card_ids, receipt, True

        receipt = _halted("max_prepare_rounds_exceeded")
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
            obs = _call_guarded("commit_observer", self._commit_observer, item)
            if not isinstance(obs, CommitObservation):
                raise _CallbackFailedError("commit_observer", "invalid_return_type")
            if obs.state is not CommitObserverState.WAITING:
                return obs
            remaining = deadline - self._clock_fn()
            if remaining <= 0:
                return None
            sleep_duration = min(self._commit_poll_interval_s, remaining)
            if sleep_duration > 0:
                self._sleep_fn(sleep_duration)

    def _replay_journaled(
        self, item: WorklistItem, batch_id: str
    ) -> tuple[Optional[WorklistItemReceipt], bool]:
        """Handle an item the journal already holds; ``(receipt, halt)``.

        Returns ``(None, False)`` when the item may be staged.
        """
        ref = self.item_ref(item.item_id)
        entry = self._journal.get(ref)
        if entry is None:
            return None, False
        status = ItemStatus(entry["status"])
        if status is ItemStatus.VERIFIED_COMMITTED:
            stored = entry.get("receipt")
            if isinstance(stored, Mapping):
                prior = WorklistItemReceipt.from_dict(stored)
                if verify_item_receipt(prior, public_key=self._public_key):
                    self._emit_status(
                        item.item_id, status, "journal_replay_already_committed"
                    )
                    return prior, False
            reason = "journal_verified_receipt_unverifiable"
        elif status in _UNRESOLVED_STATUSES:
            reason = f"journal_unresolved_prior_outcome:{status.value}"
        else:
            return None, False

        self._emit_status(item.item_id, ItemStatus.RECONCILIATION_REQUIRED, reason)
        receipt = self._make_unverified_receipt(
            batch_id=batch_id,
            item=item,
            status=ItemStatus.RECONCILIATION_REQUIRED,
            prepare_card_ids=(),
            reason=reason,
        )
        if status is not ItemStatus.RECONCILIATION_REQUIRED:
            self._record(ref, ItemStatus.RECONCILIATION_REQUIRED, receipt)
        return receipt, True

    def _process_item(
        self,
        batch_id: str,
        item: WorklistItem,
        emitted_cards: list[dict[str, Any]],
    ) -> tuple[WorklistItemReceipt, bool]:
        """Stage, await commit and verify one item; ``(receipt, halt_batch)``."""
        (
            staged_item,
            _stage_outcome,
            prepare_card_ids,
            terminal_receipt,
            should_halt,
        ) = self._stage_with_prepare_loop(batch_id, item, emitted_cards)
        if terminal_receipt is not None:
            return terminal_receipt, should_halt
        if staged_item is None:
            raise RuntimeError("staging returned neither an item nor a receipt")

        ref = self.item_ref(staged_item.item_id)
        self._record(ref, ItemStatus.AWAITING_HUMAN_COMMIT)

        def _reconcile(
            status: ItemStatus,
            reason: str,
            commit_obs: Optional[CommitObservation] = None,
            readback: Optional[ReadbackVerification] = None,
        ) -> tuple[WorklistItemReceipt, bool]:
            self._emit_status(staged_item.item_id, status, reason)
            receipt = self._make_unverified_receipt(
                batch_id=batch_id,
                item=staged_item,
                status=status,
                prepare_card_ids=prepare_card_ids,
                reason=reason,
                commit_evidence_digest=commit_obs.evidence_digest if commit_obs else "",
                readback_evidence_digest=readback.evidence_digest if readback else "",
                checked_fields=readback.checked_fields if readback else (),
            )
            return receipt, True

        try:
            commit_obs = self._await_human_commit(staged_item)
        except _CallbackFailedError as exc:
            return _reconcile(
                ItemStatus.RECONCILIATION_REQUIRED,
                f"{exc.stage}_error:{exc.error_type}",
            )

        if commit_obs is None:
            return _reconcile(
                ItemStatus.UNKNOWN_TIMEOUT,
                f"commit_outcome_unknown_after_{self._commit_timeout_s:g}s",
            )

        if commit_obs.state is CommitObserverState.SKIPPED:
            reason = commit_obs.confirmation_signal or "operator_skipped"
            self._emit_status(staged_item.item_id, ItemStatus.SKIPPED, reason)
            receipt = self._make_unverified_receipt(
                batch_id=batch_id,
                item=staged_item,
                status=ItemStatus.SKIPPED,
                prepare_card_ids=prepare_card_ids,
                reason=reason,
                commit_evidence_digest=commit_obs.evidence_digest,
            )
            return receipt, False

        if commit_obs.state is CommitObserverState.ABORTED:
            reason = commit_obs.confirmation_signal or "operator_aborted"
            self._emit_status(staged_item.item_id, ItemStatus.HALTED, reason)
            receipt = self._make_unverified_receipt(
                batch_id=batch_id,
                item=staged_item,
                status=ItemStatus.HALTED,
                prepare_card_ids=prepare_card_ids,
                reason=reason,
                commit_evidence_digest=commit_obs.evidence_digest,
            )
            return receipt, True

        try:
            readback = _call_guarded(
                "readback_verifier", self._readback_verifier, staged_item, commit_obs
            )
            if not isinstance(readback, ReadbackVerification):
                raise _CallbackFailedError("readback_verifier", "invalid_return_type")
        except _CallbackFailedError as exc:
            return _reconcile(
                ItemStatus.RECONCILIATION_REQUIRED,
                f"{exc.stage}_error:{exc.error_type}",
                commit_obs,
            )

        gap, identity_basis = self._readback_gap(staged_item, commit_obs, readback)
        if gap:
            return _reconcile(
                ItemStatus.RECONCILIATION_REQUIRED, gap, commit_obs, readback
            )

        verified_receipt = self._mint_verified_receipt(
            batch_id=batch_id,
            item=staged_item,
            prepare_card_ids=prepare_card_ids,
            commit_obs=commit_obs,
            readback=readback,
            identity_basis=identity_basis,
        )
        self._emit_status(
            staged_item.item_id,
            ItemStatus.VERIFIED_COMMITTED,
            verified_receipt.receipt_sha256,
        )
        return verified_receipt, False

    def run_batch(
        self,
        items: Sequence[WorklistItem],
        *,
        batch_id: Optional[str] = None,
    ) -> WorklistBatchResult:
        """Execute a worklist batch through draft staging, human commit, and read-back.

        Each item's outcome is journaled before the next item is staged. The
        batch stops at the first item that halts, times out or needs
        reconciliation, keeping every receipt minted before it.
        """
        refs = [self.item_ref(i.item_id) for i in items]
        resolved_batch_id = (
            batch_id.strip()
            if batch_id and batch_id.strip()
            else f"batch_{_sha256_hex('|'.join(refs).encode('utf-8'))[:12]}"
        )
        receipts: list[WorklistItemReceipt] = []
        emitted_cards: list[dict[str, Any]] = []
        unprocessed: list[str] = []
        replayed: list[str] = []
        batch_halted = False
        halt_reason = ""

        for item, ref in zip(items, refs):
            if batch_halted:
                unprocessed.append(ref)
                continue

            journaled, halt = self._replay_journaled(item, resolved_batch_id)
            if journaled is not None:
                receipts.append(journaled)
                if halt:
                    batch_halted = True
                    halt_reason = journaled.reason
                else:
                    replayed.append(ref)
                continue

            receipt, halt = self._process_item(resolved_batch_id, item, emitted_cards)
            self._record(ref, receipt.status, receipt)
            receipts.append(receipt)
            if halt:
                batch_halted = True
                halt_reason = receipt.reason

        verified_count = sum(
            1 for r in receipts if r.status is ItemStatus.VERIFIED_COMMITTED
        )
        skipped_count = sum(1 for r in receipts if r.status is ItemStatus.SKIPPED)
        reconciliation_count = sum(
            1
            for r in receipts
            if r.status
            in {ItemStatus.RECONCILIATION_REQUIRED, ItemStatus.UNKNOWN_TIMEOUT}
        )
        halted_count = sum(1 for r in receipts if r.status is ItemStatus.HALTED)

        leaf_digests = [
            compute_cohort_leaf_digest(r.item_ref, r.status, r.receipt_sha256)
            for r in receipts
        ]
        for pending_ref in unprocessed:
            leaf_digests.append(
                compute_cohort_leaf_digest(pending_ref, ItemStatus.HALTED, "")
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
            unprocessed_item_refs=tuple(unprocessed),
            leaf_digests=tuple(leaf_digests),
            batch_digest=batch_digest,
            emitted_prepare_cards=tuple(emitted_cards),
            replayed_item_refs=tuple(replayed),
        )


__all__ = [
    "WORKLIST_BATCH_SCHEMA",
    "WORKLIST_ITEM_RECEIPT_SCHEMA",
    "WORKLIST_JOURNAL_SCHEMA",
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
    "ed25519_key_id",
    "is_forbidden_commit_action",
    "make_dom_commit_observer",
    "make_pixel_commit_observer",
    "verify_item_receipt",
]
