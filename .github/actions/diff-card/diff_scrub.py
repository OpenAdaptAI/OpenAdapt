"""Cut personal data and secrets out of text before it is shown or shared.

``diff_card.py`` uses this for its reports and case cards. Like that file, it
exists twice, under ``openadapt/`` and ``.github/actions/diff-card/``, and a
test keeps the two copies identical. Standard library only.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

REDACTED = "(redacted)"
WITHHELD = "Withheld: this text may hold personal data or a secret."
MAX_SCRUB_CHARS = 4_000

# Same characters as INVISIBLE in openadapt-web/lib/jobTextGuard.js.
_INVISIBLE = re.compile(
    "[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\u00ad\u200b-\u200f"
    "\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]"
)
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_KEYWORD = (
    r"\b(?:MRN|SSN|DOB|NHS number|passport|date of birth|social security"
    r"|(?:patient|member|policy|account)(?:'s)? (?:name|id|number|no)\b)"
)
_TOKEN_PREFIX = (
    r"\b(?:sk-|gh[pousr]_|github_pat_|glpat-|xox[abeprs]-|xapp-|hf_|npm_|pypi-"
    r"|AIza|AKIA|ASIA|eyJ)[A-Za-z0-9_.-]{8,}"
)
_WEB_TLDS = (
    "com|net|org|io|ai|co|app|dev|xyz|ru|info|me|gg|ly|link|site|online|shop|top"
)
_MORE_TLDS = (
    "edu|gov|mil|uk|ca|de|fr|au|eu|cloud|tech|health|care|local|internal|example"
)
_CAPITALS = r"(?-i:(?: [A-Z][\w'-]*){0,3})"


def _ascii(pattern: str, flags: int = 0) -> re.Pattern[str]:
    # JavaScript's \b, \d and \w are ASCII only, so the ported rules are too.
    return re.compile(pattern, re.ASCII | flags)


# The refusals in openadapt-web: lib/jobTextGuard.js, then lib/commons/caseCard.mjs.
# /commons/case refuses a card that matches one, so an exported card never may.
_SITE_REFUSALS = (
    _ascii(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    _ascii(r"\b\d{3}-\d{2}-\d{4}\b"),
    _ascii(r"\b\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}\b"),
    _ascii(r"\d(?:[\s().-]?\d){6,}"),
    _ascii(
        r"(?:[a-z][a-z0-9+.-]*://|\bwww\.|\b(?:javascript|vbscript|mailto|file):"
        r"|\bdata:[a-z]+/)",
        re.I,
    ),
    _ascii(r"[<>`]|\]\("),
    _ascii(r"(?:^|[^\w])@\w"),
    _ascii(_KEYWORD, re.I),
    _ascii(r"\b(?:Mr|Mrs|Ms|Dr)\.? [A-Z]"),
    _ascii(rf"\b{_MONTH}\.? \d{{1,2}}(?:st|nd|rd|th)?,? \d{{4}}\b", re.I),
    _ascii(rf"\b\d{{1,2}}(?:st|nd|rd|th)? {_MONTH}\.?,? \d{{4}}\b", re.I),
    _ascii(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),
    _ascii(r"\b(?:sk-|gh[pousr]_|github_pat_|xox[abprs]-|AKIA|eyJ)[A-Za-z0-9_-]{8,}"),
    _ascii(r"[A-Za-z0-9_+/=-]{32,}"),
    _ascii(r"\b(?:password|passcode|api key|secret|token)\s*(?:is\b|[:=])", re.I),
    _ascii(rf"\b[a-z0-9-]+\.(?:{_WEB_TLDS})\b", re.I),
)

_LONG_TOKEN = _ascii(r"[A-Za-z0-9_+/=-]{32,}")

# What gets cut out, in order. Each takes the whole value, not just the part
# that gives it away: a path with a space in a folder name goes in one piece.
_SCRUB = (
    _ascii(r"-----BEGIN .*?(?:-----END[^-]*-----|$)"),
    _ascii(r"[a-z][a-z0-9+.-]*://\S*", re.I),
    _ascii(r"\bwww\.\S*", re.I),
    _ascii(r"\b(?:javascript|vbscript|mailto|file):\S*|\bdata:[a-z]+/\S*", re.I),
    _ascii(
        rf"\b[A-Z]:[\\/](?:[^\\/,;:*?\"<>|]*[\\/])*[^\s,;]*{_CAPITALS}",
        re.I,
    ),
    _ascii(rf"\\\\[\w.$-]+(?:\\[^\\,;]*)*\\[^\s,;]*{_CAPITALS}"),
    _ascii(rf"/(?:Users|home|root)/(?:[^/,;]*/)*[^\s,;]*{_CAPITALS}", re.I),
    _ascii(r"(?<![\w/.])(?:~|\.{1,2})?/(?:[\w.@%+-]+/)+[\w.@%+-]*"),
    _ascii(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    _ascii(_TOKEN_PREFIX),
    _ascii(r"\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.I),
    _ascii(
        r"\b(?:password|passcode|passwd|pwd|api[ _-]?key|secret|token)"
        r"\s*(?:is\b|[:=])\s*\S*",
        re.I,
    ),
    _ascii(r"(?<!\w)@\w[\w-]*"),
    _ascii(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),
    _ascii(r"(?<![\w:])(?:[0-9a-f]{0,4}:){3,7}[0-9a-f]{0,4}(?![\w:])", re.I),
    _ascii(r"\b\d{3}-\d{2}-\d{4}\b"),
    _ascii(rf"\b{_MONTH}\.? \d{{1,2}}(?:st|nd|rd|th)?,? \d{{4}}\b", re.I),
    _ascii(rf"\b\d{{1,2}}(?:st|nd|rd|th)? {_MONTH}\.?,? \d{{4}}\b", re.I),
    _ascii(r"[+(]{0,2}\d(?:[\s().+-]{0,2}\d){6,}"),
    _ascii(r"\b\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}\b"),
    re.compile(
        _KEYWORD + r"\S*(?:\s*(?:is|was|[:=#]))?"
        r"(?:(?-i:(?:\s*[A-Z][\w.'-]*){1,3})|\s*[^\s(]*)",
        re.I,
    ),
    re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Dr|Prof)\.? [A-Z][\w'-]*(?: [A-Z][\w'-]*){0,2}"),
    _LONG_TOKEN,
    _ascii(
        rf"\b(?:[a-z0-9-]+\.)+(?:{_WEB_TLDS}|{_MORE_TLDS})\b(?:[:/?#]\S*)?",
        re.I,
    ),
)

# A value under one of these names is hidden whatever it looks like.
PRIVATE_KEY_NAME = re.compile(
    r"(?:.*_)?(?:ssn|mrn|dob|birth_?date|date_of_birth|e_?mail|phone|mobile|fax"
    r"|address|street|zip|zip_code|post_?code|postal_code|passport|password|passcode"
    r"|secret|token|api_?key|insurance_id|member_id|patient_id|account_number"
    r"|policy_number|surname|last_?name|first_?name|full_?name|middle_?name"
    r"|given_?name|family_?name|maiden_?name|patient_?name|member_?name"
    r"|customer_?name|contact_?name|client_?name|guardian_?name)"
    r"|name|patient|e_?mail_.*|phone_.*|address_.*|street_.*"
)
LABEL_WORDS = frozenset(
    "patient member customer contact client guardian first last full middle given"
    " family maiden name surname email phone mobile fax home work address street zip"
    " postal code date of birth dob ssn mrn passport password passcode insurance"
    " account policy number id".split()
)


def clean_text(raw: Any) -> str:
    """One line of plain text, normalized the way the website does it."""
    if not isinstance(raw, str):
        return ""
    text = unicodedata.normalize("NFKC", raw[:MAX_SCRUB_CHARS])
    text = "".join(
        str(unicodedata.decimal(ch)) if not ch.isascii() and ch.isdecimal() else ch
        for ch in text
        if not 0xD800 <= ord(ch) <= 0xDFFF
    )
    # Line breaks become spaces before the other control characters go, so two
    # lines never run together.
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"\s+", " ", _INVISIBLE.sub("", text)).strip()


def scrub_text(raw: Any, *, keep_long_words: bool = False) -> tuple[str, bool]:
    """Cut out contact details, record numbers, paths, links and secrets."""
    text = clean_text(raw)
    before = text
    for pattern in _SCRUB:
        if keep_long_words and pattern is _LONG_TOKEN:
            continue
        text = pattern.sub(REDACTED, text)
    text = re.sub(r"\(redacted\)(?:\s*\(redacted\))+", REDACTED, text)
    return text, text != before


# A reason often quotes the value that was wrong, or the record it belongs to.
_REASON_VALUES = (
    re.compile(r"(?<!\w)(['\"`])(?!\s).*?\1(?!\w)"),
    re.compile("[\u2018\u201c].*?[\u2019\u201d](?!\\w)"),
    _ascii(r"\b[A-Za-z]+[-#:]?\d[\w-]*|\b\d+-\w[\w-]*"),
)


def scrub_reason(raw: Any, *, keep_long_words: bool = False) -> tuple[str, bool]:
    """``scrub_text``, and quoted values and IDs such as AB-104 are cut out too."""
    text = clean_text(raw)
    before = text
    # Links and paths first, while they are still in one piece.
    text, _ = scrub_text(text, keep_long_words=keep_long_words)
    for pattern in _REASON_VALUES:
        text = pattern.sub(REDACTED, text)
    return text, text != before


def _utf16_length(text: str) -> int:
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def clip(text: str, limit: int) -> str:
    """Shorten to ``limit`` as JavaScript counts it (UTF-16 units)."""
    if _utf16_length(text) <= limit:
        return text
    # Three dots, not one ellipsis: the site's NFKC step turns one into three.
    kept: list[str] = []
    size = 0
    for ch in text:
        size += _utf16_length(ch)
        if size > limit - 3:
            break
        kept.append(ch)
    return "".join(kept).rstrip() + "..."


def is_refused(text: str) -> bool:
    """True when /commons/case, or one of the extra rules here, refuses this."""
    return any(p.search(text) for p in _SITE_REFUSALS + _SCRUB)


def refuse_or_scrub_text(raw: Any, limit: int) -> tuple[str, bool]:
    """Text that is safe on a public card, and whether anything was removed.

    What can be cut out is cut out. If the result would still be refused, the
    whole text is replaced.
    """
    text, scrubbed = scrub_text(raw)
    plain = re.sub(r"\]\(", "] (", re.sub(r"[<>`]", " ", text))
    plain = re.sub(r"\s+", " ", plain).strip()
    scrubbed = scrubbed or plain != text
    clipped = clip(plain, limit)
    if is_refused(clipped):
        return clip(WITHHELD, limit), True
    return clipped, scrubbed
