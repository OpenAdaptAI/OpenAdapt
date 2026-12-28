"""Bijective Synthetic-Twin masking for screenshots and text.

Replaces known dossier strings and detected PHI/PII patterns (dates, phone
numbers, SSNs, emails, currency amounts, member IDs) with format-preserving
realistic fake values before a screenshot or prompt is sent to an external VLM,
then translates any returned synthetic tokens back to the local values.
Twins come from HMAC-SHA256 under a random per-session key, so a twin can't
be reversed by hashing candidate values. Values no dossier listed are masked
when a label, a title or the ``LAST, First`` layout marks them, and bare runs
of six or more digits always are.

Dossier values are matched by category, not only as exact strings:
case-folded, accent-stripped name components in any order (so
``LOVELACE, ADA`` and an ``Ada`` / ``Lovelace`` pair of OCR boxes both match
``Ada Lovelace``) and their punctuation-joined forms (``OBRIEN`` matches
``O'Brien``); a date in any common rendering (``Apr 14, 1988``,
``14.04.1988`` and ``04/14/1988`` all match ``1988-04-14``); and the digit
sequence of an ID wherever it appears (so ``Chart # 448812`` matches
``MRN-448812``). The masker and the leak audit in :func:`mask_screenshot_png`
call one matcher; the audit runs it on the *raw* OCR text and compares the
result against the boxes that were actually repainted.

Pillow is imported lazily inside :func:`mask_screenshot_png` so the core
package stays importable without the ``vision`` extra.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import re
import secrets
import unicodedata
import warnings
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from openadapt_flow.ir import Region
from openadapt_flow.runtime.phi_dates import (
    Reading,
    digit_renderings,
    find_dates,
    find_month_names,
    month_like,
    parse_date,
    render_like,
    same_date,
)

# Ordered PHI/PII patterns for automatic detection in OCR text and prompts.
# More specific patterns come first so overlaps resolve to the tightest match.
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_ISO_DATE_RE = re.compile(
    r"\b(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b"
)
_US_DATE_RE = re.compile(
    r"\b(?:0?[1-9]|1[0-2])/(?:0?[1-9]|[12]\d|3[01])/(?:19|20)\d{2}\b"
)
_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+1[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\w)"
)
_CURRENCY_RE = re.compile(r"\$\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\$\d+(?:\.\d{2})?")
_MEMBER_ID_RE = re.compile(
    r"\b(?:MRN|MEM|MBR|PAT|ID|POL|CLM|ACC)[-_ ]?[A-Z0-9]{4,12}\b"
)

_PATTERN_SPECS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ssn", _SSN_RE),
    ("email", _EMAIL_RE),
    ("iso_date", _ISO_DATE_RE),
    ("us_date", _US_DATE_RE),
    ("phone", _PHONE_RE),
    ("currency", _CURRENCY_RE),
    ("member_id", _MEMBER_ID_RE),
)

# Values no dossier listed, found by the label or title a screen puts next to
# them. Each pattern masks only its ``v`` group, so the label stays readable.
# A bare capitalized pair ("Save Changes") is never taken as a name: only a
# label, a title or the ``LAST, First`` layout marks one. Names are matched in
# any script ``re`` can tell upper from lower case in (Latin, Greek,
# Cyrillic), so ``Renée Çelik`` and ``Dr. Müller`` are names too.


def _char_class(test: Any, limit: int = 0x0530) -> str:
    """A regex class of every code point below ``limit`` passing ``test``."""
    runs: list[tuple[int, int]] = []
    for code in range(limit):
        if test(chr(code)):
            if runs and runs[-1][1] == code - 1:
                runs[-1] = (runs[-1][0], code)
            else:
                runs.append((code, code))
    return (
        "["
        + "".join(
            re.escape(chr(a)) if a == b else f"{re.escape(chr(a))}-{re.escape(chr(b))}"
            for a, b in runs
        )
        + "]"
    )


_UPPER = _char_class(str.isupper)
_LOWER = _char_class(str.islower)
_LETTER = r"[^\W\d_]"
_NAME_WORD = rf"{_UPPER}(?:{_LETTER}|['\-])+"
_LABELED_NAME_RE = re.compile(
    r"(?i:\b(?:patient|member|subscriber|insured|guarantor|beneficiary|client|"
    r"resident|employee|customer|full|contact)?\s*name|\bpatient|\bmember|"
    r"\bsubscriber|\binsured|\bguarantor)\s*[:#]\s*"
    rf"(?P<v>{_NAME_WORD}(?:,\s*|\s+){_NAME_WORD}(?:\s+{_UPPER}\.?(?!\w))?)"
)
_TITLED_NAME_RE = re.compile(
    rf"\b(?:Dr|Mr|Mrs|Ms|Mx)\.?\s+(?P<v>{_NAME_WORD}(?:\s+{_NAME_WORD})?)"
)
# ``OKONKWO, Margaret``: an upper-case surname of three or more letters, a
# comma and a capitalized given name. Pairs of interface words in that layout
# ("CSV, Excel", "FAQ, Help") are left alone.
_UI_WORDS = (
    "OK|CSV|PDF|FAQ|XML|JSON|HTML|API|URL|USA|NEW|ALL|YES|ADD|"
    "Cancel|Excel|Help|Save|Close|Edit|Delete|Next|Back|Yes|No|Submit|Search|"
    "Print|Export|Import|Open|View|Home|Settings|Apply|Reset|Clear|Word|Text"
)
_LAST_FIRST_RE = re.compile(
    rf"\b(?P<v>(?!(?:{_UI_WORDS}),){_UPPER}(?:{_UPPER}|['\-]){{2,}},\s?"
    rf"(?!(?:{_UI_WORDS})\b){_UPPER}(?:{_LOWER}|['\-])+(?:{_LETTER}|['\-])*)\b"
)
_LABELED_ID_RE = re.compile(
    r"(?i:\b(?:mrn|chart|medical\s+record|record|patient\s+id|member\s+id|"
    r"subscriber\s+id|account|acct|policy|claim|case)\s*(?:no\.?|number|#)?)"
    r"\s*[:#]?\s*(?P<v>(?=[A-Za-z0-9-]*\d)[A-Za-z0-9][A-Za-z0-9-]{3,})"
)
_LABELED_DOB_RE = re.compile(
    r"(?i:\b(?:dob|d\.o\.b\.|date\s+of\s+birth|birth\s*date|born))\s*[:#]?\s*"
    r"(?P<v>\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})"
)
#: Six or more digits standing alone, however many: a chart number, an
#: account number, a 13-digit national ID. An order number or a timestamp is
#: masked too; that costs a VLM a number it rarely needs, while letting an
#: unlisted MRN through would leak it.
_BARE_DIGITS_RE = re.compile(r"(?<![\w$.,/-])(?P<v>\d{6,})(?![\w/-])")

_UNLISTED_SPECS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("name", _LABELED_NAME_RE),
    ("name", _TITLED_NAME_RE),
    ("name", _LAST_FIRST_RE),
    ("generic", _LABELED_ID_RE),
    ("date", _LABELED_DOB_RE),
    ("generic", _BARE_DIGITS_RE),
)


class InsecureTwinSeedWarning(UserWarning):
    """A projector was built from a guessable seed instead of a secret key."""


_FIRST_NAMES: tuple[str, ...] = (
    "Claire",
    "David",
    "Nadia",
    "Owen",
    "Priya",
    "Samuel",
    "Tessa",
    "Victor",
    "Hannah",
    "Julian",
    "Kendra",
    "Marcus",
    "Elena",
    "Arthur",
    "Miriam",
    "Caleb",
)

_LAST_NAMES: tuple[str, ...] = (
    "Bennett",
    "Mercer",
    "Morales",
    "Keller",
    "Sato",
    "Holloway",
    "Vance",
    "Patel",
    "Nolan",
    "Brooks",
    "Castillo",
    "Okafor",
    "Lindholm",
    "Frazier",
    "Chen",
    "Gallagher",
)


@dataclass(frozen=True)
class OcrTextBox:
    """One OCR text box in full-frame pixel coordinates.

    Attributes:
        text: Recognized text inside the box.
        region: Bounding box ``(x, y, w, h)`` in screen pixels.
        confidence: Recognition confidence in ``[0, 1]``.
    """

    text: str
    region: Region
    confidence: float = 1.0

    @classmethod
    def from_ocr_line(cls, line: Any) -> "OcrTextBox":
        """Convert an ``OcrLine`` or duck-typed object with ``text`` and ``region``."""
        x, y, w, h = line.region
        return cls(
            text=str(line.text),
            region=(int(x), int(y), int(w), int(h)),
            confidence=float(getattr(line, "confidence", 1.0)),
        )


@dataclass(frozen=True)
class MaskReport:
    """Audit summary returned by :func:`mask_screenshot_png`.

    Attributes:
        total_boxes: Total OCR boxes inspected.
        masked_box_count: Number of OCR boxes repainted with synthetic twin text.
        unmasked_box_count: Number of static OCR boxes left untouched.
        masked_token_count: Total token replacements applied across all boxes.
        raw_dossier_leaks: Count of dossier keys whose tokens appear in the raw
            OCR text of a box that was not repainted, or survive in the text
            painted over a repainted box (0 when masking succeeded completely).
            Unlisted values that survive (``unlisted_leaks``) are counted
            here too, so a caller that refuses on it refuses on them.
        leaked_keys: Dossier keys that leaked, if any, then ``unlisted:<kind>``
            for each kind of unlisted value that leaked.
        leaked_box_indices: Indices into ``ocr_boxes`` of the leaking boxes.
        unlisted_leaks: Values no dossier listed (a labeled name or ID, a
            ``LAST, First`` name, a long digit run), found in a box's raw OCR
            text read with the label beside or above it, that still show in
            the text the VLM will read.
    """

    total_boxes: int
    masked_box_count: int
    unmasked_box_count: int
    masked_token_count: int
    raw_dossier_leaks: int
    leaked_keys: tuple[str, ...] = ()
    leaked_box_indices: tuple[int, ...] = ()
    unlisted_leaks: int = 0


def _hash_int(hkey: bytes, raw: str, nonce: int) -> int:
    """64 bits of HMAC-SHA256 over ``raw`` under the projector's secret key.

    Without the key, a twin says nothing about its raw value: an attacker who
    sees ``MRN-731904`` can't hash every six-digit MRN to find the original,
    as they could when twins came from an unkeyed hash with a known seed.
    """
    digest = hmac.new(hkey, f"{nonce}:{raw}".encode("utf-8"), hashlib.sha256)
    return int.from_bytes(digest.digest()[:8], "big")


def _infer_category(value: str, key_hint: Optional[str] = None) -> str:
    """Classify a raw string into a format-preserving generator category."""
    if _SSN_RE.fullmatch(value):
        return "ssn"
    if _EMAIL_RE.fullmatch(value):
        return "email"
    if _ISO_DATE_RE.fullmatch(value):
        return "iso_date"
    if _US_DATE_RE.fullmatch(value):
        return "us_date"
    if parse_date(value):
        return "date"
    if _PHONE_RE.fullmatch(value):
        return "phone"
    if _CURRENCY_RE.fullmatch(value):
        return "currency"
    if _MEMBER_ID_RE.fullmatch(value):
        return "member_id"

    hint = (key_hint or "").lower()
    if any(tok in hint for tok in ("name", "patient", "provider", "doctor")):
        return "name"
    if any(
        tok in hint for tok in ("mrn", "member", "policy", "claim", "account", "id")
    ):
        return "member_id"
    if "ssn" in hint:
        return "ssn"
    if "email" in hint:
        return "email"
    if "phone" in hint or "tel" in hint:
        return "phone"
    if any(tok in hint for tok in ("dob", "date", "birth")):
        return "date"
    if any(tok in hint for tok in ("amount", "copay", "balance", "price", "cost")):
        return "currency"

    # Multi-word alphabetic strings (e.g. "Ada Lovelace") default to name twins.
    parts = value.split()
    if 1 <= len(parts) <= 3 and all(
        p.replace("-", "").replace("'", "").isalpha() for p in parts
    ):
        if len(parts) >= 2 and all(p[0].isupper() for p in parts):
            return "name"
    return "generic"


def _gen_iso_date(hkey: bytes, raw: str, nonce: int) -> str:
    h = _hash_int(hkey, raw, nonce)
    year = 1950 + (h % 50)
    month = 1 + ((h >> 8) % 12)
    day = 1 + ((h >> 16) % 28)
    return f"{year:04d}-{month:02d}-{day:02d}"


def _gen_us_date(hkey: bytes, raw: str, nonce: int) -> str:
    h = _hash_int(hkey, raw, nonce)
    year = 1950 + (h % 50)
    month = 1 + ((h >> 8) % 12)
    day = 1 + ((h >> 16) % 28)
    parts = raw.split("/")
    pad_m = len(parts) >= 1 and len(parts[0]) == 2
    pad_d = len(parts) >= 2 and len(parts[1]) == 2
    m_str = f"{month:02d}" if pad_m else str(month)
    d_str = f"{day:02d}" if pad_d else str(day)
    return f"{m_str}/{d_str}/{year:04d}"


def _gen_date(hkey: bytes, raw: str, nonce: int) -> str:
    """A fake date in ``raw``'s layout (``Apr 14, 1988`` -> ``Jul 3, 1962``)."""
    h = _hash_int(hkey, raw, nonce)
    reading = (1950 + (h % 50), 1 + ((h >> 8) % 12), 1 + ((h >> 16) % 28))
    rendered = render_like(raw, reading) or month_like(raw, reading[1])
    return rendered if rendered is not None else _gen_generic(hkey, raw, nonce)


def _gen_ssn(hkey: bytes, raw: str, nonce: int) -> str:
    h = _hash_int(hkey, raw, nonce)
    # Valid-shaped non-real area code outside 000, 666, and 900-999.
    area = 200 + (h % 450)
    group = 10 + ((h >> 12) % 89)
    serial = 1000 + ((h >> 24) % 8999)
    return f"{area:03d}-{group:02d}-{serial:04d}"


def _gen_phone(hkey: bytes, raw: str, nonce: int) -> str:
    h = _hash_int(hkey, raw, nonce)
    area = 201 + (h % 780)
    if area == 555:
        area = 556
    exchange = 200 + ((h >> 12) % 799)
    subscriber = 1000 + ((h >> 24) % 8999)
    digits = f"{area:03d}{exchange:03d}{subscriber:04d}"

    # Preserve exact punctuation and optional leading "+1".
    raw_digits = [i for i, ch in enumerate(raw) if ch.isdigit()]
    chars = list(raw)
    if len(raw_digits) == 11 and raw[raw_digits[0]] == "1":
        target_indices = raw_digits[1:]
    else:
        target_indices = raw_digits[-10:]
    for idx, digit_char in zip(target_indices, digits):
        chars[idx] = digit_char
    return "".join(chars)


def _gen_email(hkey: bytes, raw: str, nonce: int) -> str:
    h = _hash_int(hkey, raw, nonce)
    first = _FIRST_NAMES[h % len(_FIRST_NAMES)].lower()
    last = _LAST_NAMES[(h >> 8) % len(_LAST_NAMES)].lower()
    num = 10 + ((h >> 16) % 89)
    return f"{first}.{last}{num}@example.test"


def _gen_currency(hkey: bytes, raw: str, nonce: int) -> str:
    h = _hash_int(hkey, raw, nonce)
    has_cents = "." in raw
    has_commas = "," in raw
    raw_num = raw.lstrip("$").replace(",", "")
    int_part = raw_num.split(".")[0]
    width = max(1, len(int_part))
    low = 10 ** (width - 1) if width > 1 else 1
    high = (10**width) - 1
    span = max(1, high - low + 1)
    dollars = low + (h % span)
    formatted_dollars = f"{dollars:,}" if has_commas else str(dollars)
    if has_cents:
        cents = (h >> 16) % 100
        return f"${formatted_dollars}.{cents:02d}"
    return f"${formatted_dollars}"


def _gen_member_id(hkey: bytes, raw: str, nonce: int) -> str:
    """Preserve prefix and separator layout while replacing digits deterministically."""
    h = _hash_int(hkey, raw, nonce)
    out: list[str] = []
    # Keep leading alphabetic prefix (e.g. "MRN", "MEM", "ID") so visual layout
    # and semantics stay recognizable to a VLM.
    prefix_end = 0
    while prefix_end < len(raw) and raw[prefix_end].isalpha():
        prefix_end += 1
    out.append(raw[:prefix_end])
    state = h
    for i, ch in enumerate(raw[prefix_end:], start=prefix_end):
        state = _hash_int(hkey, f"{raw}:{i}", nonce + i)
        if ch.isdigit():
            out.append(str(state % 10))
        elif ch.isupper():
            out.append(chr(ord("A") + (state % 26)))
        elif ch.islower():
            out.append(chr(ord("a") + (state % 26)))
        else:
            out.append(ch)
    return "".join(out)


def _gen_name(hkey: bytes, raw: str, nonce: int) -> str:
    h = _hash_int(hkey, raw, nonce)
    words = raw.split()
    first = _FIRST_NAMES[h % len(_FIRST_NAMES)]
    last = _LAST_NAMES[(h >> 8) % len(_LAST_NAMES)]
    if len(words) == 1:
        return first if nonce == 0 else f"{first}{nonce}"
    if len(words) == 2:
        return f"{first} {last}"
    mid = chr(ord("A") + ((h >> 16) % 26))
    return f"{first} {mid}. {last}"


def _gen_generic(hkey: bytes, raw: str, nonce: int) -> str:
    h = _hash_int(hkey, raw, nonce)
    out: list[str] = []
    for i, ch in enumerate(raw):
        v = _hash_int(hkey, f"{raw}:{i}", nonce + i)
        if ch.isdigit():
            out.append(str(v % 10))
        elif ch.isupper():
            out.append(chr(ord("A") + (v % 26)))
        elif ch.islower():
            out.append(chr(ord("a") + (v % 26)))
        else:
            out.append(ch)
    if "".join(out) == raw:
        return f"TWIN-{h % 100000:05d}"
    return "".join(out)


_GENERATORS = {
    "iso_date": _gen_iso_date,
    "us_date": _gen_us_date,
    "date": _gen_date,
    "ssn": _gen_ssn,
    "phone": _gen_phone,
    "email": _gen_email,
    "currency": _gen_currency,
    "member_id": _gen_member_id,
    "name": _gen_name,
    "generic": _gen_generic,
}


# Normalized tokens: case-folded, accent-stripped runs of letters or of digits.
# Letter/digit boundaries split, so ``MRN448812`` and ``MRN-448812`` both give
# ``["mrn", "448812"]``.
_NORM_TOKEN_RE = re.compile(r"[^\W\d_]+|\d+")
_ALPHA_COMPONENT_RE = re.compile(r"[^\W\d_]+")
_DIGIT_RUN_RE = re.compile(r"\d+")
_WORD_RE = re.compile(r"\S+")

# Categories whose alphabetic components are identifying on their own. ID-like
# categories are matched on digits only, so a label such as ``MRN:`` is not PHI.
_ALPHA_MIN_LEN = {"name": 2, "generic": 3}
# Categories whose individual digit groups (e.g. the last four of an SSN) are
# identifying on their own.
_DIGIT_GROUP_CATEGORIES = frozenset({"member_id", "ssn", "generic"})
_MIN_DIGIT_NEEDLE = 4
# Honorifics and credentials are labels, not identifying name components.
_NAME_STOPWORDS = frozenset(
    {"dr", "mr", "mrs", "ms", "mx", "jr", "sr", "md", "rn", "np", "phd"}
)
# Most adjacent OCR boxes on one line that one dossier value may span.
_MAX_SPLIT_WINDOW = 4
# Most letter components one punctuation-joined run may concatenate.
_MAX_JOINED_COMPONENTS = 4


def _fold(text: str) -> str:
    """Case-fold ``text`` and strip accents (``Lovelacé`` -> ``lovelace``)."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def normalize_tokens(text: str) -> list[str]:
    """Case-folded letter and digit tokens of ``text``, punctuation dropped."""
    return [_fold(tok) for tok in _NORM_TOKEN_RE.findall(text)]


def _digits_only(text: str) -> str:
    return "".join(_DIGIT_RUN_RE.findall(text))


def _joined_runs(word: str, offset: int = 0) -> list[tuple[int, int, str]]:
    """Punctuation-joined runs of two or more letter components in one word.

    ``O'Brien`` gives ``(0, 7, "obrien")`` and ``Smith-Jones`` gives
    ``(0, 11, "smithjones")``: the folded concatenation, so a name written
    with its punctuation matches one shown without it (``OBRIEN``), and the
    other way round. A digit between components ends the run.
    """
    comps = list(_ALPHA_COMPONENT_RE.finditer(word))
    out: list[tuple[int, int, str]] = []
    for i in range(len(comps)):
        joined = comps[i].group(0)
        for j in range(i + 1, min(len(comps), i + _MAX_JOINED_COMPONENTS)):
            if _DIGIT_RUN_RE.search(word, comps[j - 1].end(), comps[j].start()):
                break
            joined += comps[j].group(0)
            out.append(
                (offset + comps[i].start(), offset + comps[j].end(), _fold(joined))
            )
    return out


def _apply_case_style(template: str, word: str) -> str:
    """Render ``word`` in the letter case of ``template`` (upper, lower, title)."""
    letters = [ch for ch in template if ch.isalpha()]
    if letters and all(ch.isupper() for ch in letters) and len(letters) > 1:
        return word.upper()
    if letters and all(ch.islower() for ch in letters):
        return word.lower()
    return word[:1].upper() + word[1:].lower() if word else word


def infer_sensitive_category(value: str, key_hint: Optional[str] = None) -> str:
    """The category of a sensitive value (``name``, ``ssn``, ``member_id`` ...)."""
    return _infer_category(value, key_hint=key_hint)


def detect_sensitive_patterns(text: str) -> list[tuple[str, int, int]]:
    """Non-overlapping ``(category, start, end)`` spans of the PHI/PII patterns.

    The same ordered patterns :meth:`SyntheticTwinProjector.mask_text` uses for
    values that are not in the dossier: the most specific pattern wins an overlap.
    """
    found: list[tuple[str, int, int]] = []
    for category, pattern in _PATTERN_SPECS:
        for match in pattern.finditer(text):
            if all(match.end() <= s or match.start() >= e for _c, s, e in found):
                found.append((category, match.start(), match.end()))
    return sorted(found, key=lambda span: span[1])


@dataclass(frozen=True)
class _DossierNeedles:
    """Normalized match targets derived from one dossier value."""

    key: str
    alpha: dict[str, str]  # folded component or joined run -> canonical spelling
    digits: frozenset[str]
    dates: frozenset[Reading]


@dataclass(frozen=True)
class _Hit:
    """One occurrence of a dossier value in a text.

    ``parts`` are the character spans to replace: one span for a name
    component or a date, one per digit run for a digit sequence.
    """

    key: str
    kind: str  # "component", "date" or "digits"
    canonical: str
    parts: tuple[tuple[int, int], ...]

    @property
    def length(self) -> int:
        return self.parts[-1][1] - self.parts[0][0]


def _needles_for(key: str, value: str, category: str) -> _DossierNeedles:
    alpha: dict[str, str] = {}
    min_len = _ALPHA_MIN_LEN.get(category)
    if min_len is not None:
        for comp in _ALPHA_COMPONENT_RE.findall(value):
            folded = _fold(comp)
            if len(folded) >= min_len and folded not in _NAME_STOPWORDS:
                alpha.setdefault(folded, comp)
        for word in _WORD_RE.finditer(value):
            for start, end, folded in _joined_runs(word.group(0)):
                if len(folded) >= min_len:
                    alpha.setdefault(folded, word.group(0)[start:end])
    digits: set[str] = set()
    joined = _digits_only(value)
    if len(joined) >= _MIN_DIGIT_NEEDLE:
        digits.add(joined)
    if category in _DIGIT_GROUP_CATEGORIES:
        digits.update(
            run for run in _DIGIT_RUN_RE.findall(value) if len(run) >= _MIN_DIGIT_NEEDLE
        )
    # A date's numeric renderings are digit needles too, so one with no clean
    # word boundary (``DOB04/14/1988``, ``04141988``) or split across boxes
    # (``04/14/`` | ``1988``) is matched like an ID's digit sequence.
    dates = parse_date(value)
    for reading in dates:
        digits.update(digit_renderings(reading))
    return _DossierNeedles(key=key, alpha=alpha, digits=frozenset(digits), dates=dates)


class SyntheticTwinProjector:
    """Bijective mapper between local dossier/PHI values and realistic fake twins.

    Every raw value maps to a unique format-preserving synthetic twin, and
    every synthetic twin maps back to its exact original raw value.

    Twins come from HMAC-SHA256 under a secret key. By default the key is 32
    random bytes from :func:`secrets.token_bytes`, made per projector and
    never written anywhere, so twins can't be reversed by hashing every
    candidate value. Pass ``secret=`` (at least 16 bytes) to share one key
    between projectors that must agree. ``seed=`` is for tests only: it
    derives a guessable key and warns with :class:`InsecureTwinSeedWarning`.
    """

    def __init__(
        self,
        dossier: Optional[Mapping[str, str]] = None,
        *,
        secret: Optional[bytes] = None,
        seed: Optional[int] = None,
    ) -> None:
        if secret is not None and seed is not None:
            raise ValueError("pass secret= or seed=, not both")
        if secret is not None:
            if len(secret) < 16:
                raise ValueError("secret must be at least 16 bytes")
            self._hkey = bytes(secret)
        elif seed is not None:
            warnings.warn(
                "SyntheticTwinProjector(seed=...) derives a guessable key, so "
                "anyone who knows the seed can reverse short twins such as "
                "MRNs; use it only in tests. Leave seed unset for a random "
                "per-session key, or pass secret=.",
                InsecureTwinSeedWarning,
                stacklevel=2,
            )
            self._hkey = hashlib.sha256(
                f"openadapt-twin-test-seed:{int(seed)}".encode("utf-8")
            ).digest()
        else:
            self._hkey = secrets.token_bytes(32)
        self._dossier: dict[str, str] = {}
        self._raw_to_twin: dict[str, str] = {}
        self._twin_to_raw: dict[str, str] = {}
        self._needles: list[_DossierNeedles] = []
        categories: dict[str, str] = {}
        if dossier:
            for key, value in dossier.items():
                val = str(value).strip()
                if not val:
                    continue
                self._dossier[str(key)] = val
                categories[str(key)] = _infer_category(val, key_hint=str(key))
                self._needles.append(_needles_for(str(key), val, categories[str(key)]))
        self._match_dates = any(needles.dates for needles in self._needles)
        # One fake day per dossier date, rendered in each on-screen layout, so
        # ``1988-04-14`` and ``Apr 14, 1988`` share a twin day.
        self._date_twin_reading: dict[str, Reading] = {}
        # Project only after every needle is known, so no twin may carry a
        # token of any dossier value (a twin "Marcus Keller" for "Marcus Patel"
        # would otherwise leave "Marcus" on screen).
        for key, val in self._dossier.items():
            if parse_date(val):
                self._project_date(val, key)
            else:
                self.project(val, category=categories[key])

    @property
    def dossier(self) -> Mapping[str, str]:
        """Read-only view of registered dossier entries."""
        return dict(self._dossier)

    @property
    def forward_map(self) -> Mapping[str, str]:
        """Copy of the raw -> synthetic twin mapping."""
        return dict(self._raw_to_twin)

    @property
    def reverse_map(self) -> Mapping[str, str]:
        """Copy of the synthetic twin -> raw mapping."""
        return dict(self._twin_to_raw)

    def project(self, raw_value: str, *, category: Optional[str] = None) -> str:
        """Return the bijective synthetic twin for ``raw_value``."""
        if not raw_value:
            return raw_value
        existing = self._raw_to_twin.get(raw_value)
        if existing is not None:
            return existing
        cat = category or _infer_category(raw_value)
        gen = _GENERATORS.get(cat, _gen_generic)
        for nonce in range(1024):
            candidate = gen(self._hkey, raw_value, nonce)
            if (
                candidate != raw_value
                and candidate not in self._twin_to_raw
                and candidate not in self._raw_to_twin
                and not self.dossier_hits(candidate)
            ):
                self._raw_to_twin[raw_value] = candidate
                self._twin_to_raw[candidate] = raw_value
                return candidate
        raise RuntimeError(
            f"Could not allocate unique synthetic twin for category {cat!r}"
        )

    def _project_component(self, raw_sub: str, canonical: str) -> str:
        """Twin for a case/format variant ``raw_sub`` of dossier component ``canonical``.

        The twin of ``canonical`` is rendered in ``raw_sub``'s letter case and
        registered for ``raw_sub`` so :meth:`unmask_text` restores the exact
        on-screen spelling.
        """
        existing = self._raw_to_twin.get(raw_sub)
        if existing is not None:
            return existing
        base = self.project(canonical, category="name")
        if raw_sub == canonical:
            return base
        styled = _apply_case_style(raw_sub, base)
        if (
            styled.casefold() != raw_sub.casefold()
            and styled not in self._twin_to_raw
            and styled not in self._raw_to_twin
            and not self.dossier_hits(styled)
        ):
            self._raw_to_twin[raw_sub] = styled
            self._twin_to_raw[styled] = raw_sub
            return styled
        return self.project(raw_sub, category="name")

    def _project_date(self, raw_sub: str, key: str) -> str:
        """Twin for a rendering ``raw_sub`` of the dossier date under ``key``.

        Every rendering of one dossier date gets the same fake day, drawn in
        ``raw_sub``'s layout, and is registered for ``raw_sub`` so
        :meth:`unmask_text` restores the exact on-screen spelling.
        """
        existing = self._raw_to_twin.get(raw_sub)
        if existing is not None:
            return existing
        reading = self._date_twin_reading.get(key)
        if reading is None:
            for nonce in range(1024):
                h = _hash_int(self._hkey, f"date:{key}", nonce)
                candidate = (
                    1950 + (h % 50),
                    1 + ((h >> 8) % 12),
                    1 + ((h >> 16) % 28),
                )
                rendered = render_like(raw_sub, candidate)
                if rendered is not None and not self.dossier_hits(rendered):
                    reading = candidate
                    break
            if reading is None:
                return self.project(raw_sub, category="date")
            self._date_twin_reading[key] = reading
        rendered = render_like(raw_sub, reading)
        if (
            rendered is not None
            and rendered != raw_sub
            and rendered not in self._twin_to_raw
            and not self.dossier_hits(rendered)
        ):
            self._raw_to_twin[raw_sub] = rendered
            self._twin_to_raw[rendered] = raw_sub
            return rendered
        return self.project(raw_sub, category="date")

    def _match_hits(self, text: str) -> list[_Hit]:
        """Every occurrence of a dossier value in ``text``.

        This is the one matcher: :meth:`dossier_hits` (and so the leak audit),
        :meth:`split_hits` and :meth:`mask_text` all read it. A dossier value
        occurs when
        - a name component or punctuation-joined run of components appears as
          a whole folded token, in any order, case or accent (``LOVELACE, ADA``,
          ``OBRIEN`` for ``O'Brien``, ``O'Brien`` for ``OBrien``);
        - a date appears in any rendering :func:`find_dates` reads as the same
          day (``Apr 14, 1988``, ``14.04.1988``, ``4/14/88`` for ``1988-04-14``);
        - its digit sequence appears among the digits of ``text`` regardless of
          separators or prefixes (``Chart # 448812`` for ``MRN-448812``,
          ``DOB04/14/1988`` or ``04141988`` for ``1988-04-14``).
        """
        if not text or not self._needles:
            return []
        alpha_spans: list[tuple[int, int, str]] = []
        for word in _WORD_RE.finditer(text):
            alpha_spans.extend(_joined_runs(word.group(0), word.start()))
        alpha_spans.extend(
            (m.start(), m.end(), _fold(m.group(0)))
            for m in _ALPHA_COMPONENT_RE.finditer(text)
        )
        dates = find_dates(text) if self._match_dates else []
        runs = list(_DIGIT_RUN_RE.finditer(text))
        digit_str = ""
        owner: list[int] = []
        for run_idx, run in enumerate(runs):
            digit_str += run.group(0)
            owner.extend([run_idx] * len(run.group(0)))

        hits: list[_Hit] = []
        for needles in self._needles:
            for start, end, folded in alpha_spans:
                canonical = needles.alpha.get(folded)
                if canonical is not None:
                    hits.append(
                        _Hit(needles.key, "component", canonical, ((start, end),))
                    )
            for span in dates:
                if any(
                    same_date(seen, want)
                    for seen in span.readings
                    for want in needles.dates
                ):
                    hits.append(
                        _Hit(
                            needles.key,
                            "date",
                            needles.key,
                            ((span.start, span.end),),
                        )
                    )
            for needle in needles.digits:
                pos = digit_str.find(needle)
                while pos != -1:
                    run_ids = sorted(set(owner[pos : pos + len(needle)]))
                    parts = tuple(runs[i].span() for i in run_ids)
                    hits.append(_Hit(needles.key, "digits", "", parts))
                    pos = digit_str.find(needle, pos + 1)
        return hits

    def dossier_hits(self, text: str) -> set[str]:
        """Dossier keys that occur in ``text``, per :meth:`_match_hits`."""
        return {hit.key for hit in self._match_hits(text)}

    def hit_spans(self, text: str) -> list[tuple[int, int, str]]:
        """``(start, end, key)`` of every dossier occurrence in ``text``.

        One span per occurrence found by :meth:`_match_hits`, from its first
        replaced character to its last (a digit sequence written with
        separators is one span covering them).
        """
        return [
            (hit.parts[0][0], hit.parts[-1][1], hit.key)
            for hit in self._match_hits(text)
        ]

    def split_hits(self, texts: Sequence[str]) -> dict[str, set[int]]:
        """Dossier values split across consecutive ``texts``.

        ``texts`` are adjacent OCR boxes of one line, in reading order. Returns
        ``{key: indices}`` for every dossier value that occurs in the
        space-joined text of a window of up to ``_MAX_SPLIT_WINDOW`` of them
        and touches more than one: a digit sequence (``448`` | ``812``) or a
        date (``Apr`` | ``14,`` | ``1988``).
        """
        out: dict[str, set[int]] = {}
        for start in range(len(texts)):
            joined = texts[start]
            bounds = [(0, len(joined))]
            for end in range(start + 1, min(len(texts), start + _MAX_SPLIT_WINDOW)):
                offset = len(joined) + 1
                joined = f"{joined} {texts[end]}"
                bounds.append((offset, offset + len(texts[end])))
                for hit in self._match_hits(joined):
                    touched = {
                        start + i
                        for i, (lo, hi) in enumerate(bounds)
                        if any(s < hi and lo < e for s, e in hit.parts)
                    }
                    if len(touched) > 1:
                        out.setdefault(hit.key, set()).update(touched)
        return out

    def unproject(self, twin_value: str) -> str:
        """Return the original raw value for ``twin_value``, or ``twin_value`` if unknown."""
        return self._twin_to_raw.get(twin_value, twin_value)

    def unlisted_values(self, text: str, *, context: str = "") -> list[tuple[str, str]]:
        """``(kind, value)`` for each value no dossier listed in ``text``.

        ``context`` is the text just before ``text`` (the OCR box beside or
        above it, often its label), so ``Patient:`` in one box marks the name
        in the next. Only the part of a value inside ``text`` is returned.
        """
        return [(cat, text[a:b]) for cat, a, b in self._unlisted_spans(text, context)]

    def _unlisted_spans(self, text: str, context: str) -> list[tuple[str, int, int]]:
        joined = f"{context} {text}" if context else text
        offset = len(joined) - len(text)
        out: list[tuple[str, int, int]] = []
        for cat, pattern in _UNLISTED_SPECS:
            for match in pattern.finditer(joined):
                start, end = match.start("v") - offset, match.end("v") - offset
                if end > 0 and end > max(0, start):
                    out.append((cat, max(0, start), end))
        return out

    def mask_text(
        self,
        text: str,
        *,
        force_fragments: bool = False,
        context: str = "",
        extra_spans: Sequence[tuple[str, int, int]] = (),
    ) -> tuple[str, int]:
        """Replace known dossier values and detected PHI patterns in one pass.

        Exact registered values are replaced first; then every dossier
        occurrence found by :meth:`_match_hits` (longest first, digit runs
        last); then regex-detected PHI patterns, values no dossier listed
        (a name after a label such as ``Patient:`` or a title such as
        ``Dr.``, a ``LAST, First`` name, a labeled ID or birth date, a bare
        run of six or more digits) and any date with a four-digit year.

        Args:
            text: Text to mask.
            force_fragments: Replace every digit run and month name, for
                text that holds one part of a dossier value (a digit sequence
                or a date) split across adjacent OCR boxes.
            context: Text just before ``text`` on screen (the OCR box beside
                or above it), read with it to find labeled unlisted values;
                it is never masked or returned.
            extra_spans: ``(kind, start, end)`` spans of ``text`` holding an
                unlisted value found by reading the whole OCR line.

        Returns:
            A tuple ``(masked_text, replacement_count)``.
        """
        if not text:
            return text, 0

        # Non-overlapping spans: (start, end, raw_substring, category, canonical).
        spans: list[tuple[int, int, str, Optional[str], str]] = []

        def _overlaps(start: int, end: int) -> bool:
            return any(not (end <= s or start >= e) for s, e, _, _, _ in spans)

        def _add(
            start: int, end: int, category: Optional[str], canonical: str = ""
        ) -> None:
            if not _overlaps(start, end):
                spans.append((start, end, text[start:end], category, canonical))

        # 1. Known registered raw values (longest first to prefer full names/IDs).
        known_raws = sorted(self._raw_to_twin.keys(), key=len, reverse=True)
        for raw in known_raws:
            if not raw or raw not in text:
                continue
            search_from = 0
            while True:
                idx = text.find(raw, search_from)
                if idx == -1:
                    break
                _add(idx, idx + len(raw), None)
                search_from = idx + len(raw)

        # 2. Dossier occurrences from the shared matcher.
        hits = sorted(
            self._match_hits(text), key=lambda h: (h.kind == "digits", -h.length)
        )
        for hit in hits:
            category = {"component": "component", "date": "date"}.get(
                hit.kind, "generic"
            )
            for start, end in hit.parts:
                _add(start, end, category, hit.canonical)

        # 3. Every digit run and month name of a box holding part of a split
        # dossier value.
        if force_fragments:
            for run in _DIGIT_RUN_RE.finditer(text):
                _add(run.start(), run.end(), "generic")
            for start, end in find_month_names(text):
                _add(start, end, "date")

        # 4. Regex-detected PHI patterns, then any full-year date, in uncovered
        # regions.
        for cat, pattern in _PATTERN_SPECS:
            for match in pattern.finditer(text):
                _add(match.start(), match.end(), cat)
        # 5. Values no dossier listed: labeled or titled names, labeled IDs and
        # birth dates, and long bare digit runs, read with the label beside.
        # A value partly covered already (a dossier first name in an
        # unlisted full name) has every uncovered piece masked too.
        for cat, start, end in [*self._unlisted_spans(text, context), *extra_spans]:
            for a, b in _uncovered(start, end, [(s0, e0) for s0, e0, *_ in spans]):
                while a < b and not text[a].isalnum():
                    a += 1
                while b > a and not text[b - 1].isalnum():
                    b -= 1
                if a < b:
                    _add(a, b, cat)
        for span in find_dates(text):
            if span.full_year:
                _add(span.start, span.end, "date")

        if not spans:
            return text, 0

        spans.sort(key=lambda item: item[0])
        pieces: list[str] = []
        cursor = 0
        for start, end, raw_sub, span_cat, canonical in spans:
            if start > cursor:
                pieces.append(text[cursor:start])
            if span_cat == "component":
                pieces.append(self._project_component(raw_sub, canonical))
            elif span_cat == "date" and canonical:
                pieces.append(self._project_date(raw_sub, canonical))
            else:
                pieces.append(self.project(raw_sub, category=span_cat))
            cursor = end
        if cursor < len(text):
            pieces.append(text[cursor:])
        return "".join(pieces), len(spans)

    def unmask_text(self, text: str) -> str:
        """Translate synthetic twin tokens in ``text`` back to their real values."""
        if not text or not self._twin_to_raw:
            return text

        spans: list[tuple[int, int, str]] = []

        def _overlaps(start: int, end: int) -> bool:
            return any(not (end <= s or start >= e) for s, e, _ in spans)

        twins = sorted(self._twin_to_raw.keys(), key=len, reverse=True)
        for twin in twins:
            if not twin or twin not in text:
                continue
            search_from = 0
            while True:
                idx = text.find(twin, search_from)
                if idx == -1:
                    break
                end = idx + len(twin)
                if not _overlaps(idx, end):
                    spans.append((idx, end, self._twin_to_raw[twin]))
                search_from = end

        if not spans:
            return text

        spans.sort(key=lambda item: item[0])
        pieces: list[str] = []
        cursor = 0
        for start, end, original in spans:
            if start > cursor:
                pieces.append(text[cursor:start])
            pieces.append(original)
            cursor = end
        if cursor < len(text):
            pieces.append(text[cursor:])
        return "".join(pieces)


def unmask_text(text: str, projector: SyntheticTwinProjector) -> str:
    """Translate synthetic twin tokens returned by a VLM back to local dossier values."""
    return projector.unmask_text(text)


def _sample_background_rgb(
    img: Any, x0: int, y0: int, x1: int, y1: int
) -> tuple[int, int, int]:
    """Estimate the solid background color around a bounding box using border pixels."""
    w, h = img.size
    samples: list[tuple[int, int, int]] = []
    top_y = max(0, y0 - 1)
    bot_y = min(h - 1, y1)
    left_x = max(0, x0 - 1)
    right_x = min(w - 1, x1)

    step_x = max(1, (x1 - x0) // 8)
    for px in range(max(0, x0), min(w, x1), step_x):
        samples.append(img.getpixel((px, top_y)))
        samples.append(img.getpixel((px, bot_y)))

    step_y = max(1, (y1 - y0) // 4)
    for py in range(max(0, y0), min(h, y1), step_y):
        samples.append(img.getpixel((left_x, py)))
        samples.append(img.getpixel((right_x, py)))

    if not samples:
        return (255, 255, 255)
    rs = sorted(p[0] for p in samples)
    gs = sorted(p[1] for p in samples)
    bs = sorted(p[2] for p in samples)
    mid = len(samples) // 2
    return (int(rs[mid]), int(gs[mid]), int(bs[mid]))


def _contrast_text_rgb(bg: tuple[int, int, int]) -> tuple[int, int, int]:
    """Pick dark text on light backgrounds and light text on dark backgrounds."""
    luminance = 0.299 * bg[0] + 0.587 * bg[1] + 0.114 * bg[2]
    return (24, 24, 24) if luminance >= 128.0 else (240, 240, 240)


def _load_fitted_font(box_h: int) -> Any:
    """Load a Pillow font sized to fit inside ``box_h`` pixels."""
    from PIL import ImageFont

    target_size = max(10, int(round(box_h * 0.72)))
    try:
        return ImageFont.load_default(size=target_size)
    except TypeError:
        return ImageFont.load_default()


def mask_screenshot_png(
    png_bytes: bytes,
    ocr_boxes: Sequence[OcrTextBox],
    projector: SyntheticTwinProjector,
) -> tuple[bytes, MaskReport]:
    """Paint format-preserving synthetic twin text over PHI OCR boxes in a PNG.

    Boxes whose text contains no dossier entries or detected PHI patterns are
    left completely untouched so static UI labels keep their exact pixels.

    The report's leak audit does not trust the masker: it finds every box whose
    raw OCR text holds a dossier token and counts a leak when that box was not
    repainted or the text painted over it still holds one. Callers that send
    the image off the machine must refuse when ``raw_dossier_leaks > 0``.

    Args:
        png_bytes: Original screenshot PNG bytes.
        ocr_boxes: OCR text boxes in screenshot pixel coordinates.
        projector: Bijective :class:`SyntheticTwinProjector` instance.

    Returns:
        A tuple ``(masked_png_bytes, MaskReport)``.
    """
    from PIL import Image, ImageDraw

    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    w, h = img.size
    draw = ImageDraw.Draw(img)

    # Required set, from the RAW OCR text: boxes holding any dossier value,
    # plus boxes holding part of a dossier value (a digit sequence or a date)
    # split across adjacent boxes on one line.
    raw_hits: list[set[str]] = [projector.dossier_hits(box.text) for box in ocr_boxes]
    split_boxes: set[int] = set()
    lines = _reading_lines(ocr_boxes)
    for line in lines:
        for key, positions in projector.split_hits(
            [ocr_boxes[i].text for i in line]
        ).items():
            for pos in positions:
                raw_hits[line[pos]].add(key)
                split_boxes.add(line[pos])

    # A label and its value are often separate OCR boxes ("Patient:" |
    # "Marisol" | "Quenby"): unlisted values are found on the whole line's
    # text, read after a label box just above it, and mapped back to the
    # part of each box they cover.
    line_spans = _line_unlisted_spans(projector, ocr_boxes, lines)
    raw_unlisted = [
        [(kind, box.text[a:b]) for kind, a, b in line_spans.get(idx, ())]
        for idx, box in enumerate(ocr_boxes)
    ]

    masked_box_count = 0
    masked_token_count = 0
    repainted: set[int] = set()
    painted_texts: dict[int, str] = {}

    for idx, box in enumerate(ocr_boxes):
        masked_text, count = projector.mask_text(
            box.text,
            force_fragments=idx in split_boxes,
            extra_spans=line_spans.get(idx, ()),
        )
        if count == 0:
            continue

        rx, ry, rw, rh = box.region
        if rw <= 0 or rh <= 0:
            continue
        x0 = max(0, min(w - 1, int(rx)))
        y0 = max(0, min(h - 1, int(ry)))
        x1 = max(x0 + 1, min(w, int(rx + rw)))
        y1 = max(y0 + 1, min(h, int(ry + rh)))

        bg = _sample_background_rgb(img, x0, y0, x1, y1)
        fg = _contrast_text_rgb(bg)
        draw.rectangle((x0, y0, x1, y1), fill=bg)

        font = _load_fitted_font(y1 - y0)
        text_y = y0 + max(0, ((y1 - y0) - max(10, int((y1 - y0) * 0.72))) // 2)
        draw.text((x0 + 2, text_y), masked_text, fill=fg, font=font)

        repainted.add(idx)
        painted_texts[idx] = masked_text
        masked_box_count += 1
        masked_token_count += count

    # Leak audit: a box that holds a dossier token in its raw OCR text leaks
    # when it was not repainted, or when the text painted over it still holds
    # a dossier token (the painter would render PHI back into the image).
    leaked_keys: set[str] = set()
    leaked_boxes: set[int] = set()
    for idx, keys in enumerate(raw_hits):
        if not keys:
            continue
        residual = (
            projector.dossier_hits(painted_texts[idx]) if idx in repainted else keys
        )
        if residual:
            leaked_keys.update(residual)
            leaked_boxes.add(idx)
    # Re-check split dossier values on what the VLM will now read per line.
    for line in lines:
        visible = [painted_texts.get(i, ocr_boxes[i].text) for i in line]
        for key, positions in projector.split_hits(visible).items():
            leaked_keys.add(key)
            leaked_boxes.update(line[pos] for pos in positions)
    leaked = [key for key in projector.dossier if key in leaked_keys]
    # Unlisted values found in the raw text must not show in what the VLM
    # will read: an unrepainted box, or one painted with the value kept.
    unlisted_kinds: list[str] = []
    unlisted_leaks = 0
    for idx, found in enumerate(raw_unlisted):
        visible_text = painted_texts.get(idx, ocr_boxes[idx].text)
        for kind, value in found:
            # Every word of the value is audited on its own, so a value only
            # partly replaced still counts. A word inside a dossier value is
            # the audit above's to count.
            dossier = [p for hit in projector._match_hits(value) for p in hit.parts]
            words = [
                t.group(0)
                for t in re.finditer(r"\w+", value)
                if len(t.group(0)) > 1
                and not any(a <= t.start() and t.end() <= b for a, b in dossier)
            ]
            if any(
                re.search(rf"(?<!\w){re.escape(t)}(?!\w)", visible_text) for t in words
            ):
                unlisted_leaks += 1
                leaked_boxes.add(idx)
                if f"unlisted:{kind}" not in unlisted_kinds:
                    unlisted_kinds.append(f"unlisted:{kind}")

    out = io.BytesIO()
    img.save(out, format="PNG")
    report = MaskReport(
        total_boxes=len(ocr_boxes),
        masked_box_count=masked_box_count,
        unmasked_box_count=len(ocr_boxes) - masked_box_count,
        masked_token_count=masked_token_count,
        raw_dossier_leaks=len(leaked) + unlisted_leaks,
        leaked_keys=(*leaked, *unlisted_kinds),
        leaked_box_indices=tuple(sorted(leaked_boxes)),
        unlisted_leaks=unlisted_leaks,
    )
    return out.getvalue(), report


def _uncovered(
    start: int, end: int, covered: Sequence[tuple[int, int]]
) -> list[tuple[int, int]]:
    """The parts of ``[start, end)`` that no span in ``covered`` overlaps."""
    pieces = [(start, end)]
    for c0, c1 in sorted(covered):
        nxt: list[tuple[int, int]] = []
        for a, b in pieces:
            if c1 <= a or c0 >= b:
                nxt.append((a, b))
                continue
            if a < c0:
                nxt.append((a, c0))
            if c1 < b:
                nxt.append((c1, b))
        pieces = nxt
    return pieces


def _label_above(ocr_boxes: Sequence[OcrTextBox], first: int) -> str:
    """A label box (ending in ``:``) just above box ``first`` that overlaps
    it horizontally, or ""."""
    x, y, w, h = ocr_boxes[first].region
    best: tuple[int, int] | None = None
    for idx, box in enumerate(ocr_boxes):
        if idx == first or not box.text.rstrip().endswith(":"):
            continue
        bx, by, bw, bh = box.region
        gap = y - (by + bh)
        if gap < 0 or gap > 1.5 * max(1, h, bh):
            continue
        if min(x + max(1, w), bx + max(1, bw)) <= max(x, bx):
            continue  # not above it
        if best is None or gap < best[0]:
            best = (gap, idx)
    return ocr_boxes[best[1]].text if best is not None else ""


def _line_unlisted_spans(
    projector: SyntheticTwinProjector,
    ocr_boxes: Sequence[OcrTextBox],
    lines: Sequence[Sequence[int]],
) -> dict[int, list[tuple[str, int, int]]]:
    """Unlisted values found on each line's space-joined text (read after a
    label box just above the line), as ``(kind, start, end)`` spans of each
    box they cover."""
    out: dict[int, list[tuple[str, int, int]]] = {}
    for line in lines:
        joined = ""
        bounds: list[tuple[int, int]] = []
        for i in line:
            if joined:
                joined += " "
            bounds.append((len(joined), len(joined) + len(ocr_boxes[i].text)))
            joined += ocr_boxes[i].text
        above = _label_above(ocr_boxes, line[0])
        for kind, start, end in projector._unlisted_spans(joined, above):
            for i, (lo, hi) in zip(line, bounds):
                a, b = max(start, lo), min(end, hi)
                if a < b:
                    out.setdefault(i, []).append((kind, a - lo, b - lo))
    return out


def _reading_lines(ocr_boxes: Sequence[OcrTextBox]) -> list[list[int]]:
    """Group box indices into text lines (vertical overlap), each sorted by x."""
    order = sorted(
        range(len(ocr_boxes)),
        key=lambda i: (ocr_boxes[i].region[1], ocr_boxes[i].region[0]),
    )
    lines: list[list[int]] = []
    for idx in order:
        _, y, _, bh = ocr_boxes[idx].region
        placed = False
        for line in lines:
            _, ly, _, lh = ocr_boxes[line[0]].region
            overlap = min(y + bh, ly + lh) - max(y, ly)
            if overlap > 0.5 * max(1, min(bh, lh)):
                line.append(idx)
                placed = True
                break
        if not placed:
            lines.append([idx])
    return [sorted(line, key=lambda i: ocr_boxes[i].region[0]) for line in lines]
