"""A privacy boundary in front of everything that leaves this computer.

A computer-use model has to see the screen to act on it, and the screen holds
names, record numbers and dates of birth. This boundary sits between the
local session and anything outbound (a model request, a hosted tool, a log
line) and does three things, in real time:

1. :class:`WindowAllowlistPolicy` refuses capture and egress while any window
   that is not on the caller's allowlist is exposed, in front or behind.
2. :class:`PreEgressTokenizer` replaces every sensitive value with an opaque
   session token (``[PT_01]``, ``[MRN_01]``, ``[DOB_01]`` ...) in text,
   accessibility trees, OCR boxes and frame overlays. The model plans with
   tokens. Tokens are counters, not hashes: they carry nothing of the value.
3. :meth:`PreEgressTokenizer.rehydrate_for_local_input` turns tokens back into
   the real values only where input is typed into the local application, and
   :meth:`PreEgressTokenizer.assert_no_raw_egress` stops any outbound payload
   or log line that still holds a raw value.

It builds on :mod:`openadapt_flow.runtime.synthetic_twin_mask`, which replaces
values with realistic fakes. The matcher is that module's: case-folded,
accent-stripped name parts in any order, a date in any rendering, an
identifier's digits wherever they appear. The tokenizer is accepted wherever
that module takes a projector, so :func:`mask_screenshot_png` paints tokens
over a frame and runs its own leak audit.

Nothing here names an application. Sensitive values, extra patterns and the
window allowlist are data the caller supplies. The token table never leaves
the process: it is not serialized, logged or included in any error.
"""

from __future__ import annotations

import base64
import binascii
import copy
import dataclasses
import functools
import hashlib
import html
import inspect
import re
import threading
import urllib.parse
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from openadapt_flow.agent_guard.desktop_commit_gate import (
    WindowAllowlist,
    WindowRule,
    WindowTarget,
)
from openadapt_flow.runtime.phi_dates import find_dates, find_month_names
from openadapt_flow.runtime.synthetic_twin_mask import (
    MaskReport,
    OcrTextBox,
    SyntheticTwinProjector,
    detect_sensitive_patterns,
    infer_sensitive_category,
    mask_screenshot_png,
    normalize_tokens,
)

__all__ = [
    "PreEgressBoundary",
    "PreEgressTokenizer",
    "RawEgressError",
    "UnknownTokenError",
    "WindowAllowlistPolicy",
    "WindowExposure",
    "WindowExposureBlocked",
]

TOKEN_RE = re.compile(r"\[([A-Z]{2,8})_(\d{2,})\]")
_DOB_LABEL_RE = re.compile(
    r"(?:\bdob\b|\bd\.o\.b\.?|\bdate\s+of\s+birth\b|\bbirth\s*date\b|\bborn\b)"
    r"[\s:#=\-]*(?:on\s+)?\Z",
    re.I,
)
_ZERO_WIDTH_RE = re.compile("[​‌‍⁠﻿­]")
_SPACED_LETTERS_RE = re.compile(
    r"(?<![^\W\d_])(?:[^\W\d_][ .\-_]){2,}[^\W\d_](?![^\W\d_])"
)
_SPACED_DIGITS_RE = re.compile(r"(?<!\d)(?:\d[ .\-_]){3,}\d(?!\d)")
_BASE64_RE = re.compile(r"[A-Za-z0-9+/_-]{16,}={0,2}")
_JOINABLE_GAP_RE = re.compile(r"[\s,.'’\-/]{0,3}\Z")
_DIGIT_RUN_RE = re.compile(r"\d+")
#: Shortest whole value matched with all spacing and punctuation removed.
_MIN_COMPACT = 6
_BINARY_MAGIC = (b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"RIFF", b"BM", b"%PDF")

#: Token prefix per value category.
_CATEGORY_PREFIX = {
    "name": "PT",
    "ssn": "SSN",
    "email": "EMAIL",
    "phone": "PHONE",
    "iso_date": "DOB",
    "us_date": "DOB",
    "date": "DOB",
    "member_id": "ID",
    "currency": "AMT",
    "generic": "VAL",
}
#: A hint in the caller's key or the value's own prefix picks a narrower one.
_ID_HINTS = (("mrn", "MRN"), ("pol", "POL"), ("clm", "CLM"), ("claim", "CLM"))
_PREFIX_OK = re.compile(r"[A-Z]{2,8}\Z")


class RawEgressError(RuntimeError):
    """An outbound payload or log line still holds a sensitive value.

    ``leaks`` lists where, as ``(entry, kind, position)``: the caller's label
    for the entry (or the pattern name), how it matched, and the payload
    position. Neither the list nor the message holds the value.
    """

    def __init__(self, code: str, leaks: Sequence[tuple[str, str, str]] = ()) -> None:
        self.code = code
        self.leaks = tuple(leaks)
        entries = sorted({entry for entry, _kind, _where in self.leaks})
        detail = (
            f" ({len(self.leaks)} place(s); entries: {', '.join(entries)})"
            if entries
            else ""
        )
        super().__init__(
            f"pre-egress boundary stopped an outbound payload: {code}{detail}"
        )


class UnknownTokenError(ValueError):
    """Text for local input holds a token this session never issued."""

    def __init__(self, token: str) -> None:
        super().__init__(f"unknown session token {token}; nothing was typed")
        self.token = token


class WindowExposureBlocked(RuntimeError):
    """Capture or egress was refused because of the windows on screen."""

    def __init__(self, exposure: "WindowExposure") -> None:
        super().__init__(f"pre-egress boundary blocked capture: {exposure.code}")
        self.exposure = exposure
        self.code = exposure.code


# -- windows -----------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class WindowExposure:
    """Whether the windows on screen may be captured. Holds no window title."""

    allowed: bool
    code: str
    exposed: int = 0
    unapproved: int = 0


class WindowAllowlistPolicy:
    """Allow capture and egress only while every exposed window is approved.

    ``visible`` is every window whose pixels or accessibility tree a capture
    could include: the foreground window and anything showing behind it.
    Capture is refused when the foreground window or the visible set is
    unknown, when nothing is in front, or when any of them is not on the
    allowlist. An empty allowlist allows nothing.
    """

    def __init__(self, allowlist: WindowAllowlist | Iterable[WindowRule]) -> None:
        self.allowlist = (
            allowlist
            if isinstance(allowlist, WindowAllowlist)
            else WindowAllowlist(tuple(allowlist))
        )

    def evaluate(
        self,
        *,
        foreground: Optional[WindowTarget],
        visible: Optional[Sequence[WindowTarget]],
    ) -> WindowExposure:
        if foreground is None or visible is None:
            return WindowExposure(False, "windows_unknown")
        exposed = [foreground, *[w for w in visible if w != foreground]]
        if not self.allowlist.permits(foreground):
            unapproved = sum(1 for w in exposed if not self.allowlist.permits(w))
            return WindowExposure(
                False, "foreground_not_allowed", len(exposed), unapproved
            )
        unapproved = sum(1 for w in exposed if not self.allowlist.permits(w))
        if unapproved:
            return WindowExposure(
                False, "background_not_allowed", len(exposed), unapproved
            )
        return WindowExposure(True, "ok", len(exposed), 0)

    def require(
        self,
        *,
        foreground: Optional[WindowTarget],
        visible: Optional[Sequence[WindowTarget]],
    ) -> WindowExposure:
        exposure = self.evaluate(foreground=foreground, visible=visible)
        if not exposure.allowed:
            raise WindowExposureBlocked(exposure)
        return exposure


# -- tokens ------------------------------------------------------------------


def _prefix_for(key: str, value: str, category: str) -> str:
    if category == "member_id":
        hint = f"{key} {value}".lower()
        for needle, prefix in _ID_HINTS:
            if needle in hint:
                return prefix
    return _CATEGORY_PREFIX.get(category, "VAL")


def _text_variants(text: str) -> list[str]:
    """Readings of *text* a leak could hide in: as is, decoded, re-joined."""
    stripped = _ZERO_WIDTH_RE.sub("", text)
    seen: list[str] = []

    def add(candidate: str) -> None:
        candidate = TOKEN_RE.sub(" ", candidate)
        if candidate.strip() and candidate not in seen:
            seen.append(candidate)

    add(stripped)
    add(urllib.parse.unquote_plus(stripped))
    add(html.unescape(stripped))
    joined = _SPACED_LETTERS_RE.sub(
        lambda m: re.sub(r"[ .\-_]", "", m.group(0)), stripped
    )
    joined = _SPACED_DIGITS_RE.sub(lambda m: re.sub(r"[ .\-_]", "", m.group(0)), joined)
    add(joined)
    for match in _BASE64_RE.finditer(stripped):
        chunk = match.group(0).replace("-", "+").replace("_", "/")
        chunk += "=" * (-len(chunk) % 4)
        try:
            decoded = base64.b64decode(chunk, validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            continue
        add(decoded)
    return seen


class PreEgressTokenizer:
    """Reversible masking of sensitive values into opaque session tokens.

    ``sensitive`` maps the caller's label for each value to the value
    (``{"patient_name": "Ada Lovelace", "mrn": "MRN-448812"}``). The label
    picks the token prefix and is the only thing an error ever names.
    ``categories`` overrides the kind guessed for a label (``name``, ``ssn``,
    ``email``, ``phone``, ``date``, ``member_id``, ``generic``).
    ``custom_patterns`` maps a token prefix (2 to 8 capital letters) to a
    regular expression for values that can't be listed ahead of time. With
    ``detect_patterns`` (the default) SSNs, email addresses, phone numbers,
    prefixed identifiers and dates labeled as a date of birth are found
    without being listed.

    One token stands for one exact piece of text, so typing a token back
    types exactly what was on screen. Tokens are numbered in the order they
    are issued and say nothing about the value.
    """

    def __init__(
        self,
        sensitive: Optional[Mapping[str, str]] = None,
        *,
        categories: Optional[Mapping[str, str]] = None,
        custom_patterns: Optional[Mapping[str, str | re.Pattern[str]]] = None,
        detect_patterns: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._entries: dict[str, str] = {}
        self._categories: dict[str, str] = {}
        self._projector: Optional[SyntheticTwinProjector] = None
        self._token_by_surface: dict[str, str] = {}
        self._surface_by_token: dict[str, str] = {}
        self._counters: dict[str, int] = {}
        self._detect = bool(detect_patterns)
        self._custom: list[tuple[str, re.Pattern[str]]] = []
        self._masked_frames: set[str] = set()
        for prefix, pattern in (custom_patterns or {}).items():
            if not _PREFIX_OK.match(prefix):
                raise ValueError("a custom token prefix is 2 to 8 capital letters")
            self._custom.append((prefix, re.compile(pattern)))
        for key, value in (sensitive or {}).items():
            self.add_sensitive(key, value, category=(categories or {}).get(key))

    def __repr__(self) -> str:
        return (
            f"PreEgressTokenizer(entries={len(self._entries)}, "
            f"tokens={len(self._surface_by_token)})"
        )

    # -- registration --------------------------------------------------------

    def add_sensitive(
        self, key: str, value: Any, *, category: Optional[str] = None
    ) -> str:
        """Register one sensitive value. Returns its token."""
        text = str(value).strip()
        if not text:
            raise ValueError("a sensitive value can't be empty")
        with self._lock:
            self._entries[str(key)] = text
            self._categories[str(key)] = category or infer_sensitive_category(
                text, key_hint=str(key)
            )
            self._projector = None
            return self._token_for(text, str(key), self._categories[str(key)])

    def token_for(self, key: str) -> str:
        """The token that stands for a registered value, to write a task with."""
        with self._lock:
            value = self._entries[key]
            return self._token_for(value, key, self._categories[key])

    @property
    def dossier(self) -> Mapping[str, str]:
        """Registered labels. Present so the screenshot masker accepts this object."""
        return dict(self._entries)

    @property
    def token_count(self) -> int:
        return len(self._surface_by_token)

    def _matcher(self) -> SyntheticTwinProjector:
        if self._projector is None:
            self._projector = SyntheticTwinProjector(dict(self._entries))
        return self._projector

    def _compact_hits(self, text: str) -> set[str]:
        """Labels whose whole value appears in *text* once case, accents,
        spacing and punctuation are removed (``A d a L o v e l a c e``)."""
        compact = "".join(normalize_tokens(TOKEN_RE.sub(" ", text)))
        if len(compact) < _MIN_COMPACT:
            return set()
        hits = set()
        for key, value in self._entries.items():
            needle = "".join(normalize_tokens(value))
            if len(needle) >= _MIN_COMPACT and needle in compact:
                hits.add(key)
        return hits

    def _token_for(self, surface: str, key: Optional[str], category: str) -> str:
        existing = self._token_by_surface.get(surface)
        if existing is not None:
            return existing
        prefix = (
            category
            if _PREFIX_OK.match(category)
            else _prefix_for(key or "", surface, category)
        )
        number = self._counters.get(prefix, 0) + 1
        self._counters[prefix] = number
        token = f"[{prefix}_{number:02d}]"
        self._token_by_surface[surface] = token
        self._surface_by_token[token] = surface
        return token

    # -- matching (the screenshot masker calls these) ------------------------

    def dossier_hits(self, text: str) -> set[str]:
        """Labels of registered values that occur in *text*, in any rendering."""
        with self._lock:
            if not self._entries:
                return set()
            return self._matcher().dossier_hits(TOKEN_RE.sub(" ", text))

    def split_hits(self, texts: Sequence[str]) -> dict[str, set[int]]:
        """Registered values split across adjacent *texts* (OCR boxes, tree nodes)."""
        with self._lock:
            if not self._entries:
                return {}
            return self._matcher().split_hits([TOKEN_RE.sub(" ", t) for t in texts])

    def _pattern_spans(self, text: str) -> list[tuple[int, int, str]]:
        spans: list[tuple[int, int, str]] = []
        for prefix, pattern in self._custom:
            spans.extend(
                (m.start(), m.end(), prefix)
                for m in pattern.finditer(text)
                if m.group(0)
            )
        if self._detect:
            for category, start, end in detect_sensitive_patterns(text):
                if category in ("iso_date", "us_date", "currency"):
                    continue  # a bare date or amount is not identifying by itself
                spans.append((start, end, category))
            for span in find_dates(text):
                if _DOB_LABEL_RE.search(text[: span.start]):
                    spans.append((span.start, span.end, "date"))
        return spans

    def _spans(
        self, text: str, force_fragments: bool
    ) -> list[tuple[int, int, Optional[str], str]]:
        """Non-overlapping ``(start, end, key, category)`` spans to replace."""
        found: list[tuple[int, int, Optional[str], str]] = []
        if self._entries:
            for h_start, h_end, h_key in self._matcher().hit_spans(text):
                found.append(
                    (h_start, h_end, h_key, self._categories.get(h_key, "generic"))
                )
        found.extend((s, e, None, cat) for s, e, cat in self._pattern_spans(text))
        # A token this session issued passes through as it is (the model's own
        # earlier output holds them). Any other text shaped like a token gets
        # a token of its own, so it is typed back as itself, never as a value.
        found.extend(
            (m.start(), m.end(), None, "LIT")
            for m in TOKEN_RE.finditer(text)
            if m.group(0) not in self._surface_by_token
        )
        if force_fragments:
            found.extend(
                (m.start(), m.end(), None, "FRAG") for m in _DIGIT_RUN_RE.finditer(text)
            )
            found.extend((s, e, None, "FRAG") for s, e in find_month_names(text))
        found.sort(key=lambda span: (span[0], -(span[1] - span[0])))
        merged: list[tuple[int, int, Optional[str], str]] = []
        for start, end, key, category in found:
            if merged:
                p_start, p_end, p_key, p_category = merged[-1]
                overlaps = start < p_end
                same_value = (
                    key is not None
                    and key == p_key
                    and start >= p_end
                    and _JOINABLE_GAP_RE.match(text[p_end:start]) is not None
                )
                if overlaps or same_value:
                    # The longer piece names the kind of value; a registered
                    # label, if either piece has one, names the entry.
                    longer = (end - start) > (p_end - p_start)
                    merged[-1] = (
                        p_start,
                        max(p_end, end),
                        p_key if p_key is not None else key,
                        category if longer else p_category,
                    )
                    continue
            merged.append((start, end, key, category))
        return merged

    # -- outbound ------------------------------------------------------------

    def mask_text(self, text: str, *, force_fragments: bool = False) -> tuple[str, int]:
        """Replace every sensitive value in *text* with its token.

        Returns ``(masked_text, replacements)``. ``force_fragments`` also
        replaces every digit run and month name, for text that holds one piece
        of a value split across adjacent OCR boxes.
        """
        if not text:
            return text, 0
        with self._lock:
            spans = self._spans(text, force_fragments)
            if not spans:
                return text, 0
            out: list[str] = []
            cursor = 0
            for start, end, key, category in spans:
                out.append(text[cursor:start])
                surface = text[start:end]
                if (
                    key is None
                    and category not in ("LIT", "FRAG")
                    and surface not in self._token_by_surface
                ):
                    # A value found by pattern is remembered, so another
                    # rendering of it is matched too.
                    key = f"detected_{category.lower()}_{len(self._entries) + 1}"
                    self._entries[key] = surface
                    self._categories[key] = category
                    self._projector = None
                out.append(self._token_for(surface, key, category))
                cursor = end
            out.append(text[cursor:])
            return "".join(out), len(spans)

    def tokenize(self, text: str) -> str:
        """*text* with every sensitive value replaced by its token."""
        return self.mask_text(text)[0]

    def tokenize_payload(self, payload: Any) -> Any:
        """A copy of *payload* with every string, key and number tokenized.

        Walks mappings, sequences, sets, dataclasses, pydantic models and
        plain objects. Raw bytes are refused unless they are a frame this
        tokenizer masked (:meth:`mask_frame`): bytes can't be read for
        sensitive values here, and an unread screenshot must not leave.
        """
        return self._walk(payload, self._tokenize_leaf)

    def _tokenize_leaf(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.mask_text(value)[0]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            masked, count = self.mask_text(str(value))
            return masked if count else value
        if isinstance(value, (bytes, bytearray, memoryview)):
            raw = bytes(value)
            if hashlib.sha256(raw).hexdigest() in self._masked_frames:
                return raw
            if raw.startswith(_BINARY_MAGIC):
                raise RawEgressError("unmasked_binary")
            try:
                return self.mask_text(raw.decode("utf-8"))[0].encode("utf-8")
            except UnicodeDecodeError:
                raise RawEgressError("unmasked_binary") from None
        return value

    def _walk(self, value: Any, leaf: Callable[[Any], Any]) -> Any:
        if value is None or isinstance(
            value, (bool, str, int, float, bytes, bytearray, memoryview)
        ):
            return leaf(value)
        if isinstance(value, Mapping):
            return {self._walk(k, leaf): self._walk(v, leaf) for k, v in value.items()}
        if isinstance(value, tuple) and hasattr(value, "_fields"):
            return type(value)(*(self._walk(v, leaf) for v in value))
        if isinstance(value, (list, tuple, set, frozenset)):
            return type(value)(self._walk(v, leaf) for v in value)
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            clone = copy.copy(value)
            for item in dataclasses.fields(value):
                object.__setattr__(
                    clone, item.name, self._walk(getattr(value, item.name), leaf)
                )
            return clone
        if hasattr(value, "model_copy") and hasattr(value, "model_dump"):
            fields = {name: getattr(value, name) for name in type(value).model_fields}
            return value.model_copy(
                update={name: self._walk(item, leaf) for name, item in fields.items()}
            )
        if hasattr(value, "__dict__") and not callable(value):
            clone = copy.copy(value)
            for name, item in vars(value).items():
                object.__setattr__(clone, name, self._walk(item, leaf))
            return clone
        # Something that can't be read can't be shown to be clean.
        raise RawEgressError("uninspectable_value")

    def mask_frame(
        self, png_bytes: bytes, ocr_boxes: Sequence[OcrTextBox]
    ) -> tuple[bytes, MaskReport]:
        """Paint tokens over the sensitive OCR boxes of a screenshot.

        Uses :func:`mask_screenshot_png` and its leak audit. Raises
        :class:`RawEgressError` if the audit finds a value left in the frame.
        The returned bytes are the only frame :meth:`tokenize_payload` and
        :meth:`assert_no_raw_egress` let through.
        """
        masked, report = mask_screenshot_png(png_bytes, ocr_boxes, self)  # type: ignore[arg-type]
        if report.raw_dossier_leaks:
            raise RawEgressError(
                "frame_leak",
                [(key, "frame", "ocr_box") for key in report.leaked_keys],
            )
        self._masked_frames.add(hashlib.sha256(masked).hexdigest())
        return masked, report

    # -- local input ---------------------------------------------------------

    def rehydrate_for_local_input(self, text: str) -> str:
        """*text* with each session token replaced by the real value.

        Call this only where text is typed or pasted into the local
        application. The result holds real values and must not be logged or
        sent anywhere; :meth:`assert_no_raw_egress` stops it if it is. A token
        this session never issued raises :class:`UnknownTokenError`, so a
        made-up token is never typed as if it were data.
        """
        if not isinstance(text, str):
            raise TypeError("local input text must be a string")

        def restore(match: re.Match[str]) -> str:
            surface = self._surface_by_token.get(match.group(0))
            if surface is None:
                raise UnknownTokenError(match.group(0))
            return surface

        with self._lock:
            return TOKEN_RE.sub(restore, text)

    def rehydrate_payload(self, payload: Any) -> Any:
        """A copy of *payload* with tokens in every string restored, for local input."""

        def leaf(value: Any) -> Any:
            if isinstance(value, str):
                return self.rehydrate_for_local_input(value)
            if isinstance(value, (bytes, bytearray, memoryview)):
                try:
                    text = bytes(value).decode("utf-8")
                except UnicodeDecodeError:
                    return bytes(value)
                return self.rehydrate_for_local_input(text).encode("utf-8")
            return value

        return self._walk(payload, leaf)

    # -- the leak guard ------------------------------------------------------

    def find_raw_egress(self, payload: Any) -> list[tuple[str, str, str]]:
        """Every place *payload* still holds a sensitive value.

        Returns ``(entry, kind, position)`` rows; empty means clean. Checks
        every string, mapping key, number and text-like byte string, in each
        reading a value could hide in: URL- and HTML-encoded, base64, written
        backwards, with zero-width characters or with spaces between the
        characters, and split across adjacent strings.
        """
        leaks: list[tuple[str, str, str]] = []
        leaves: list[tuple[str, str]] = []
        key_positions: set[str] = set()

        def visit(value: Any, where: str) -> None:
            if value is None or isinstance(value, bool):
                return
            if isinstance(value, str):
                leaves.append((where, value))
            elif isinstance(value, (int, float)):
                leaves.append((where, str(value)))
            elif isinstance(value, (bytes, bytearray, memoryview)):
                raw = bytes(value)
                if hashlib.sha256(raw).hexdigest() in self._masked_frames:
                    return
                if raw.startswith(_BINARY_MAGIC):
                    leaks.append(("binary", "unmasked_binary", where))
                    return
                leaves.append((where, raw.decode("utf-8", errors="ignore")))
                leaves.append((where, raw.decode("latin-1")))
            elif isinstance(value, Mapping):
                for index, (key, item) in enumerate(value.items()):
                    key_positions.add(f"{where}.key{index}")
                    visit(key, f"{where}.key{index}")
                    visit(item, f"{where}.value{index}")
            elif isinstance(value, (list, tuple, set, frozenset)):
                for index, item in enumerate(value):
                    visit(item, f"{where}[{index}]")
            elif dataclasses.is_dataclass(value) and not isinstance(value, type):
                for index, item in enumerate(dataclasses.fields(value)):
                    visit(getattr(value, item.name), f"{where}.field{index}")
            elif hasattr(value, "model_dump"):
                visit(value.model_dump(), where)
            elif isinstance(value, BaseException):
                visit(str(value), where)
                visit(list(value.args), where)
            elif hasattr(value, "__dict__") and not callable(value):
                for index, item in enumerate(vars(value).values()):
                    visit(item, f"{where}.attr{index}")
            else:
                leaves.append((where, str(value)))

        visit(payload, "$")
        with self._lock:
            for where, text in leaves:
                for variant in _text_variants(text):
                    for key in sorted(self.dossier_hits(variant)):
                        leaks.append((key, "value", where))
                    for _start, _end, category in self._pattern_spans(variant):
                        leaks.append((f"pattern:{category.lower()}", "pattern", where))
                # Written backwards: registered values only (patterns reversed
                # would match ordinary text).
                bare = TOKEN_RE.sub(" ", _ZERO_WIDTH_RE.sub("", text))
                for key in sorted(self.dossier_hits(bare[::-1])):
                    leaks.append((key, "value", where))
                for key in sorted(
                    self._compact_hits(bare) | self._compact_hits(bare[::-1])
                ):
                    leaks.append((key, "value", where))
            # A value split across neighbours: all values in reading order, and
            # the same slot of sibling nodes (the text of each node in a tree).
            values = [leaf for leaf in leaves if leaf[0] not in key_positions]
            groups: dict[str, list[tuple[str, str]]] = {"": values}
            for leaf in values:
                slot = re.sub(r"\[\d+\]", "[*]", leaf[0])
                groups.setdefault(slot, []).append(leaf)
            for group in groups.values():
                if len(group) < 2:
                    continue
                found = self.split_hits([text for _where, text in group])
                for key, positions in found.items():
                    leaks.append((key, "split_value", group[min(positions)][0]))
        unique: list[tuple[str, str, str]] = []
        for row in leaks:
            if row not in unique:
                unique.append(row)
        return unique

    def assert_no_raw_egress(self, payload: Any) -> None:
        """Stop if *payload* (an outbound request, a tool result, a log line)
        holds a raw sensitive value. Raises :class:`RawEgressError`."""
        leaks = self.find_raw_egress(payload)
        if leaks:
            raise RawEgressError("raw_value_in_payload", leaks)


# -- the boundary ------------------------------------------------------------


class PreEgressBoundary:
    """One object in front of everything outbound.

    ``window_probe`` returns ``(foreground, visible_windows)`` for the screen
    right now; with a ``window_policy`` it is consulted before every outbound
    payload. A policy without a probe, or a probe that fails, blocks.
    """

    def __init__(
        self,
        tokenizer: PreEgressTokenizer,
        *,
        window_policy: Optional[WindowAllowlistPolicy] = None,
        window_probe: Optional[
            Callable[
                [], tuple[Optional[WindowTarget], Optional[Sequence[WindowTarget]]]
            ]
        ] = None,
    ) -> None:
        self.tokenizer = tokenizer
        self.window_policy = window_policy
        self._window_probe = window_probe
        self.stats = {"outbound": 0, "rehydrated": 0, "blocked": 0}

    def describe(self) -> str:
        """What this boundary enforces, as one code for a capability report."""
        return (
            "tokenized_window_allowlist"
            if self.window_policy is not None
            else "tokenized"
        )

    def check_windows(self) -> Optional[WindowExposure]:
        """Refuse unless every exposed window is approved. None without a policy."""
        if self.window_policy is None:
            return None
        foreground: Optional[WindowTarget] = None
        visible: Optional[Sequence[WindowTarget]] = None
        if self._window_probe is not None:
            try:
                foreground, visible = self._window_probe()
            except Exception:
                foreground, visible = None, None
        try:
            return self.window_policy.require(foreground=foreground, visible=visible)
        except WindowExposureBlocked:
            self.stats["blocked"] += 1
            raise

    def outbound(self, payload: Any) -> Any:
        """The copy of *payload* that may leave: windows checked, values
        tokenized, and the result checked again by the leak guard."""
        self.check_windows()
        try:
            masked = self.tokenizer.tokenize_payload(payload)
            self.tokenizer.assert_no_raw_egress(masked)
        except RawEgressError:
            self.stats["blocked"] += 1
            raise
        self.stats["outbound"] += 1
        return masked

    def outbound_frame(
        self, png_bytes: bytes, ocr_boxes: Sequence[OcrTextBox]
    ) -> bytes:
        """A screenshot that may leave: windows checked, tokens painted over
        every sensitive OCR box."""
        self.check_windows()
        try:
            masked, _report = self.tokenizer.mask_frame(png_bytes, ocr_boxes)
        except RawEgressError:
            self.stats["blocked"] += 1
            raise
        self.stats["outbound"] += 1
        return masked

    def rehydrate_for_local_input(self, text: str) -> str:
        """Tokens back to real values, for typing into the local application only."""
        restored = self.tokenizer.rehydrate_for_local_input(text)
        self.stats["rehydrated"] += 1
        return restored

    def local_input(self, payload: Any) -> Any:
        """A copy of *payload* with tokens restored, for the local input boundary."""
        restored = self.tokenizer.rehydrate_payload(payload)
        self.stats["rehydrated"] += 1
        return restored

    def assert_no_raw_egress(self, payload: Any) -> None:
        try:
            self.tokenizer.assert_no_raw_egress(payload)
        except RawEgressError:
            self.stats["blocked"] += 1
            raise

    # -- adapters ``openadapt.wrap`` uses -------------------------------------

    def wrap_tool(self, tool: Callable[..., Any]) -> Callable[..., Any]:
        """Put the boundary around a local tool a model calls.

        The model's arguments hold tokens; they are restored just before the
        tool runs here. What the tool returns goes back toward the model, so
        it is tokenized and leak-checked first. An exception's text is
        tokenized the same way before it is re-raised.
        """
        boundary = self

        def leaving(result: Any) -> Any:
            if (
                dataclasses.is_dataclass(result)
                and not isinstance(result, type)
                and hasattr(result, "receipt")
            ):
                # A wrap() envelope: the receipt stays a local record.
                envelope: Any = result
                return dataclasses.replace(
                    envelope, value=boundary.outbound(envelope.value)
                )
            return boundary.outbound(result)

        def failed(exc: BaseException) -> None:
            exc.args = tuple(
                boundary.tokenizer.tokenize(a) if isinstance(a, str) else a
                for a in exc.args
            )

        if inspect.iscoroutinefunction(tool):

            @functools.wraps(tool)
            async def guarded_async(*args: Any, **kwargs: Any) -> Any:
                real_args = boundary.local_input(list(args))
                real_kwargs = boundary.local_input(dict(kwargs))
                try:
                    result = await tool(*real_args, **real_kwargs)
                except RawEgressError:
                    raise
                except Exception as exc:
                    failed(exc)
                    raise
                return leaving(result)

            return guarded_async

        @functools.wraps(tool)
        def guarded(*args: Any, **kwargs: Any) -> Any:
            real_args = boundary.local_input(list(args))
            real_kwargs = boundary.local_input(dict(kwargs))
            try:
                result = tool(*real_args, **real_kwargs)
            except RawEgressError:
                raise
            except Exception as exc:
                failed(exc)
                raise
            return leaving(result)

        return guarded

    def wrap_act_agent(self, agent: Any) -> Any:
        """Put the boundary around an agent with ``.act(observation, task, history)``.

        Everything passed to ``.act`` is on its way to a model, so it is
        tokenized and leak-checked. The action that comes back is headed for
        the local application, so its tokens are restored.
        """
        return _BoundedActAgent(agent, self)


class _BoundedActAgent:
    def __init__(self, agent: Any, boundary: PreEgressBoundary) -> None:
        self._agent = agent
        self._boundary = boundary

    def act(self, *args: Any, **kwargs: Any) -> Any:
        safe_args = self._boundary.outbound(list(args))
        safe_kwargs = self._boundary.outbound(dict(kwargs))
        return self._boundary.local_input(self._agent.act(*safe_args, **safe_kwargs))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._agent, name)
