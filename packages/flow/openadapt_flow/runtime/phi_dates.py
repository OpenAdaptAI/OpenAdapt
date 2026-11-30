"""Find calendar dates in text in every common display form.

One date has many renderings: ``1988-04-14``, ``04/14/1988``, ``4/14/88``,
``14.04.1988``, ``04 / 14 / 1988``, ``Apr 14, 1988``, ``14-Apr-1988``,
``April 14th 1988``, ``1988 Apr 14``. :func:`find_dates` returns each date-shaped span in a text
with every ``(year, month, day)`` reading it can have (a numeric date with the
year last may be month-first or day-first), and the role of each field so a
twin can be rendered in the same layout. The PHI masker and its leak audit
both match dossier dates through this one function.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

_FULL_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_MONTH_NUMBER: dict[str, int] = {}
for _num, _full in enumerate(_FULL_MONTHS, start=1):
    _MONTH_NUMBER[_full.casefold()] = _num
    _MONTH_NUMBER[_full[:3].casefold()] = _num
_MONTH_NUMBER["sept"] = 9

_MON = (
    "(?:{})".format("|".join(sorted(_MONTH_NUMBER, key=len, reverse=True)))
    + r"(?![^\W\d_])\.?"
)
_MONTH_NAME_RE = re.compile(rf"(?<![^\W\d_]){_MON}", re.IGNORECASE)
_ORD = r"(?:st|nd|rd|th)?"
# Separators between month-name date fields; may be empty ("14Apr1988").
_SEP = r"[\s./,-]*"

# Each pattern names its fields; ``mon`` is a month name, ``a``/``b``/``c`` are
# numeric fields whose roles depend on their widths.
_MONTH_FIRST_RE = re.compile(
    rf"(?<!\w)(?P<mon>{_MON}){_SEP}(?P<d>\d{{1,2}}){_ORD}[\s./,-]+(?P<y>\d{{4}}|\d{{2}})(?!\w)",
    re.IGNORECASE,
)
_DAY_FIRST_RE = re.compile(
    rf"(?<!\w)(?P<d>\d{{1,2}}){_ORD}{_SEP}(?:of\s+)?(?P<mon>{_MON}){_SEP}(?P<y>\d{{4}}|\d{{2}})(?!\w)",
    re.IGNORECASE,
)
_YEAR_FIRST_RE = re.compile(
    rf"(?<!\w)(?P<y>\d{{4}}){_SEP}(?P<mon>{_MON}){_SEP}(?P<d>\d{{1,2}}){_ORD}(?!\w)",
    re.IGNORECASE,
)
# A numeric separator may carry one space on either side (``04 / 14 / 1988``);
# both separators of a date are written the same way.
_NUMERIC_RE = re.compile(
    r"(?<![\w./-])(?P<a>\d{1,4})(?P<sep> ?[./-] ?| )(?P<b>\d{1,2})(?P=sep)"
    r"(?P<c>\d{1,4})(?![\w]|[./-]\d)"
)

Reading = tuple[int, int, int]  # (year, month, day); a 2-digit year stays < 100
Fields = tuple[tuple[int, int, str], ...]  # (start, end, role) per field


@dataclass(frozen=True)
class DateSpan:
    """One date-shaped span of a text.

    Attributes:
        start: Offset of the first character.
        end: Offset just past the last character.
        readings: Every valid ``(year, month, day)`` the span can denote.
        fields: ``(start, end, role)`` of each field for the first reading,
            role one of ``"y"``, ``"m"``, ``"d"``, ``"mon"`` (month name).
        full_year: Whether the year is written with four digits.
    """

    start: int
    end: int
    readings: frozenset[Reading]
    fields: Fields
    full_year: bool


def _valid(month: int, day: int) -> bool:
    return 1 <= month <= 12 and 1 <= day <= 31


def _named_span(match: re.Match[str]) -> Optional[DateSpan]:
    month = _MONTH_NUMBER[match.group("mon").rstrip(".").casefold()]
    day = int(match.group("d"))
    year_text = match.group("y")
    if not _valid(month, day):
        return None
    fields = tuple(
        sorted(
            (
                (match.start("y"), match.end("y"), "y"),
                (match.start("mon"), match.end("mon"), "mon"),
                (match.start("d"), match.end("d"), "d"),
            )
        )
    )
    return DateSpan(
        start=match.start(),
        end=match.end(),
        readings=frozenset({(int(year_text), month, day)}),
        fields=fields,
        full_year=len(year_text) == 4,
    )


def _numeric_span(match: re.Match[str]) -> Optional[DateSpan]:
    a, b, c = match.group("a"), match.group("b"), match.group("c")
    spans = {role: match.span(role) for role in ("a", "b", "c")}
    # Candidate layouts as (year, month, day) group names, most common first.
    if len(a) == 4 and len(c) <= 2:
        layouts = [("a", "b", "c"), ("a", "c", "b")]
    elif len(c) in (2, 4) and len(a) <= 2:
        layouts = [("c", "a", "b"), ("c", "b", "a")]
        if len(c) == 2:
            layouts.append(("a", "b", "c"))
    else:
        return None
    values = {"a": int(a), "b": int(b), "c": int(c)}
    readings: list[Reading] = []
    fields: Fields = ()
    for y_role, m_role, d_role in layouts:
        reading = (values[y_role], values[m_role], values[d_role])
        if not _valid(reading[1], reading[2]) or reading in readings:
            continue
        if not readings:
            fields = tuple(
                sorted(
                    (
                        (*spans[y_role], "y"),
                        (*spans[m_role], "m"),
                        (*spans[d_role], "d"),
                    )
                )
            )
        readings.append(reading)
    if not readings:
        return None
    year_width = len(match.group(layouts[0][0]))
    return DateSpan(
        start=match.start(),
        end=match.end(),
        readings=frozenset(readings),
        fields=fields,
        full_year=year_width == 4,
    )


def find_dates(text: str) -> list[DateSpan]:
    """Non-overlapping date spans of ``text``, month-name forms first."""
    found: list[DateSpan] = []

    def _free(start: int, end: int) -> bool:
        return all(end <= s.start or start >= s.end for s in found)

    for pattern in (_MONTH_FIRST_RE, _DAY_FIRST_RE, _YEAR_FIRST_RE):
        for match in pattern.finditer(text):
            span = _named_span(match)
            if span is not None and _free(span.start, span.end):
                found.append(span)
    for match in _NUMERIC_RE.finditer(text):
        span = _numeric_span(match)
        if span is not None and _free(span.start, span.end):
            found.append(span)
    return sorted(found, key=lambda s: s.start)


def parse_date(value: str) -> frozenset[Reading]:
    """Readings of ``value`` when the whole string is one date, else empty."""
    stripped = value.strip()
    spans = find_dates(stripped)
    if len(spans) == 1 and spans[0].start == 0 and spans[0].end == len(stripped):
        return spans[0].readings
    return frozenset()


def digit_renderings(reading: Reading) -> frozenset[str]:
    """Digit sequences of ``reading`` in every numeric layout with a 4-digit year.

    ``(1988, 4, 14)`` gives ``04141988``, ``14041988``, ``19880414`` and their
    unpadded forms (``4141988``). A date written without separators
    (``04141988``), glued to a label (``DOB04/14/1988``) or split across OCR
    boxes (``04/14/`` | ``1988``) still holds one of them among its digits.
    Empty for a 2-digit year, whose short sequences would match too much.
    """
    year, month, day = reading
    if year < 1000:
        return frozenset()
    out: set[str] = set()
    for m, d in ((f"{month:02d}", f"{day:02d}"), (str(month), str(day))):
        out.update((f"{m}{d}{year}", f"{d}{m}{year}", f"{year}{m}{d}"))
    return frozenset(out)


def same_date(a: Reading, b: Reading) -> bool:
    """Whether two readings denote the same date (a 2-digit year matches mod 100)."""
    if a[1:] != b[1:]:
        return False
    if a[0] == b[0]:
        return True
    return min(a[0], b[0]) < 100 and a[0] % 100 == b[0] % 100


def _styled(template: str, word: str) -> str:
    letters = [ch for ch in template if ch.isalpha()]
    if letters and all(ch.isupper() for ch in letters) and len(letters) > 1:
        return word.upper()
    if letters and all(ch.islower() for ch in letters):
        return word.lower()
    return word


def _ordinal(day: int) -> str:
    if 10 <= day % 100 <= 20:
        return "th"
    return {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")


def render_like(raw: str, reading: Reading) -> Optional[str]:
    """Render ``reading`` in the layout of the single date ``raw``, or ``None``.

    Field order, separators, zero padding (when ``raw`` shows a leading zero),
    year width, ordinal suffixes, and the month name's length and letter case
    are kept.
    """
    spans = find_dates(raw)
    if len(spans) != 1 or spans[0].start != 0 or spans[0].end != len(raw):
        return None
    fields = spans[0].fields
    zero_padded = any(
        role in ("m", "d") and raw[start] == "0" and end - start == 2
        for start, end, role in fields
    )
    year, month, day = reading
    pieces: list[str] = []
    cursor = 0
    for start, end, role in fields:
        pieces.append(raw[cursor:start])
        field = raw[start:end]
        if role == "y":
            pieces.append(f"{year % 100:02d}" if len(field) == 2 else f"{year:04d}")
        elif role == "mon":
            name = _FULL_MONTHS[month - 1]
            bare = field.rstrip(".")
            if len(bare) <= 4:
                name = name[:3]
            pieces.append(_styled(bare, name) + field[len(bare) :])
        else:
            number = month if role == "m" else day
            pieces.append(f"{number:02d}" if zero_padded else str(number))
            suffix = raw[end : end + 2]
            if role == "d" and suffix.casefold() in ("st", "nd", "rd", "th"):
                pieces.append(_styled(suffix, _ordinal(day)))
                end += 2
        cursor = end
    pieces.append(raw[cursor:])
    return "".join(pieces)


def find_month_names(text: str) -> list[tuple[int, int]]:
    """Spans of month names in ``text`` (``Apr``, ``April``, ``SEPT.``)."""
    return [m.span() for m in _MONTH_NAME_RE.finditer(text)]


def month_like(raw: str, month: int) -> Optional[str]:
    """Month ``month`` in the length and case of the month name ``raw``, or ``None``."""
    if not _MONTH_NAME_RE.fullmatch(raw):
        return None
    bare = raw.rstrip(".")
    name = _FULL_MONTHS[month - 1]
    if len(bare) <= 4:
        name = name[:3]
    return _styled(bare, name) + raw[len(bare) :]
