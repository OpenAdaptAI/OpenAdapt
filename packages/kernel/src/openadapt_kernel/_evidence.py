"""Decide whether text on a screen or page proves a value or a commit.

This is the one strict matcher OpenAdapt's verifiers share. It answers with
three verdicts, and only ``MATCH`` may count as proof:

- ``MATCH``: the text shows the expected value as the whole field, or bound
  to its label;
- ``MISMATCH``: the text is legible and doesn't show the value;
- ``AMBIGUOUS``: the text holds the value but doesn't prove the field holds
  it. Examples are the value inside longer text, one label with two values,
  and a date that reads two ways. Treat it like ``MISMATCH`` when deciding
  whether to pass, and report it as unproven.

Rules for :func:`match_field`:

1. A value bound to its label (``Dose: 5 mg``) is tried before the whole
   text. When the label is present, its bound value decides, and a second,
   different value for the same label is ``AMBIGUOUS``. A label binds only at
   the start of a line or after ``|``, ``;`` or a tab, with only punctuation
   between. A word before it (``Previous Patient ID:``, ``Error: Claim
   ID:``, ``Name: Jane Doe Previous MRN:``) may name another record, so the
   label doesn't bind there. A single-line ``Patient: X DOB: Y`` therefore
   binds ``Patient`` but not ``DOB``.
2. The bound value must be the value and nothing more, except unit words
   after a number (``5 mg``, ``250.00 USD``). Anything else in it is
   ``AMBIGUOUS``: a status (``CLM-1 not found``, ``(void)``), a comparator
   (``<5``, ``5+``), a trailing sign or ``CR``/``DR``, or an aside
   (``Jane Sample (not this patient)``).
3. Without a label binding, ``MATCH`` needs the whole text to equal the value
   under its kind. A value found inside longer text, as whole tokens, is
   ``AMBIGUOUS``. A value found only inside a longer token is ``MISMATCH``.
4. A token boundary excludes joining punctuation: ``-``, ``,``, ``.``, ``/``
   or ``@`` with a letter or digit on the far side, and ``:`` between digits.
   So ``2026-11`` is not in ``2026-11-29`` and ``John Smith`` is not in
   ``John Smith-Jones``.
5. Numbers compare as whole numeric tokens, with sign, currency and thousands
   separators, by value. ``250`` never matches ``1,250.00`` and ``5`` never
   matches ``50 mg``. A value with a leading zero (``007``) is an identifier
   and compares as written.
6. Names and text compare as whole tokens, ignoring case and runs of spaces.

Kinds (``kind=``): ``text``, ``name``, ``code`` (case, spaces, ``-``, ``.``
and ``/`` ignored, but separators must line up when both sides have them),
``date``, ``number``, ``currency``, and ``auto``, which guesses
conservatively with :func:`infer_kind`.

:func:`phrase_affirmed` checks a commit confirmation such as ``Saved`` or
``Signed`` across two frames. The phrase must be absent before and present
after, as whole tokens. A question mark, a modal, future or conditional form
(``should``, ``will``, ``must``, ``can``, ``to be``, ``are you sure``, ``if``,
``once``) or a negation or failure word (``Not``, ``Error``, ``rolled
back``, ``draft``, ``0 records``) on the phrase's line or the lines next to
it, a negation or failure word on any line that is new since the first
frame, or a control label (``Confirm``, ``Cancel``, ``OK``, ``Sign``) next to
the phrase makes it ``AMBIGUOUS``.

The canonical copy is ``openadapt_types/evidence.py`` in the openadapt-types
package. The launcher (``openadapt/_evidence.py``) and the kernel
(``openadapt_kernel/_evidence.py``) carry byte-identical copies, so neither
needs a new dependency; a test fails when the copies drift. The corpus in
``packages/types/tests/evidence_corpus.json`` pins the verdicts.

Standard library only: ``re``, ``datetime`` and ``decimal``. No model calls.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Literal, Optional

__all__ = [
    "EvidenceKind",
    "FieldEvidence",
    "Verdict",
    "evaluate_field",
    "has_negation_or_modal",
    "infer_kind",
    "match_field",
    "occurrences",
    "phrase_affirmed",
]

EvidenceKind = Literal["auto", "text", "name", "code", "date", "number", "currency"]
_Resolved = Literal["text", "name", "code", "date", "number", "currency"]
_KINDS = frozenset({"auto", "text", "name", "code", "date", "number", "currency"})


class Verdict(str, Enum):
    """The answer for one value. Only ``MATCH`` may pass."""

    MATCH = "match"
    MISMATCH = "mismatch"
    AMBIGUOUS = "ambiguous"

    @property
    def passes(self) -> bool:
        return self is Verdict.MATCH


@dataclass(frozen=True)
class FieldEvidence:
    """A verdict with what it rests on.

    ``basis`` is ``label`` (the value bound to its label decided), ``whole``
    (the whole text equals the value), ``contained`` (the value is inside
    longer text, never proof) or ``absent``.
    """

    verdict: Verdict
    basis: Literal["label", "whole", "contained", "absent"]
    kind: str
    bound_values: tuple[str, ...] = ()


# --- token boundaries -------------------------------------------------------

#: Punctuation that joins two tokens into one when a letter or digit is on
#: the far side: ``Smith-Jones``, ``1,250``, ``2026-11-29``, ``a/b``, ``x@y``.
_JOINERS = frozenset("-,./@")


def _wordish(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _left_ok(text: str, start: int) -> bool:
    if start <= 0:
        return True
    prev = text[start - 1]
    if _wordish(prev):
        return False
    if start >= 2 and _wordish(text[start - 2]):
        if prev in _JOINERS:
            return False
        if (
            prev == ":"
            and text[start - 2].isdigit()
            and text[start : start + 1].isdigit()
        ):
            return False
    return True


def _right_ok(text: str, end: int) -> bool:
    if end >= len(text):
        return True
    nxt = text[end]
    if _wordish(nxt):
        return False
    if end + 1 < len(text) and _wordish(text[end + 1]):
        if nxt in _JOINERS:
            return False
        if nxt == ":" and text[end + 1].isdigit() and text[end - 1 : end].isdigit():
            return False
    return True


#: Characters :mod:`re` matches as one, case ignored, beyond a shared
#: lowercase (``re._casefix``): ``i`` and dotless ``ı``, ``s`` and long
#: ``ſ``, ``µ`` and ``μ``, Greek and Cyrillic letter variants, and two
#: ligatures, each read as the first of its group.
_CASE_GROUPS = (
    "i\u0131", "s\u017f", "\u00b5\u03bc", "\u0345\u03b9\u1fbe", "\u0390\u1fd3",
    "\u03b0\u1fe3", "\u03b2\u03d0", "\u03b5\u03f5", "\u03b8\u03d1", "\u03ba\u03f0",
    "\u03c0\u03d6", "\u03c1\u03f1", "\u03c2\u03c3", "\u03c6\u03d5", "\u0432\u1c80",
    "\u0434\u1c81", "\u043e\u1c82", "\u0441\u1c83", "\u0442\u1c84\u1c85",
    "\u044a\u1c86", "\u0463\u1c87", "\u1c88\ua64b", "\u1e61\u1e9b", "\ufb05\ufb06",
)  # fmt: skip
_CASE_PEER = {ch: group[0] for group in _CASE_GROUPS for ch in group}

#: Where a token may start: the text's start, or past a character no word
#: holds (:func:`_left_ok` reads the rest).
_AFTER_NON_WORD = re.compile(r"(?<!\w)")


def _fold(text: str) -> str:
    """``text`` with each character as :mod:`re` compares it, case ignored:
    its simple lowercase (``İ`` is ``i``), then the first of its group in
    :data:`_CASE_GROUPS`. One character for each, so a place in it is the
    same place in ``text``."""
    if text.isascii():
        return text.lower()
    return "".join(_CASE_PEER.get(low, low) for low in (ch.lower()[0] for ch in text))


#: A run of characters no space is: a token as :meth:`str.split` reads one
#: (``\s`` is what :meth:`str.isspace` reads, as :func:`_spans` reads a gap).
_CHUNK = re.compile(r"\S+")


def _phrase_spans(text: str, folded: str, parts: list[str]) -> list[tuple[int, int]]:
    """Where ``parts``, the words of a value (:func:`_fold`), two or more,
    appear in ``text`` (``folded``) as whole tokens, any run of spaces
    between each two: the first ending a run of characters no space is
    (:data:`_CHUNK`) where a token may start, each between them a whole run,
    the last starting one where a token may end. The runs between are found
    by one pass over the text's runs (Knuth-Morris-Pratt over each run's
    number), never compared again from each place one starts, so a value
    repeating a word (``a a ... a b``) beside a text repeating it is read in
    time linear in the two, every place found, overlapping or not; compared
    as strings, never compiled as a pattern, so no value is kept in
    :mod:`re`'s cache."""
    runs = [(m.start(), m.end()) for m in _CHUNK.finditer(text)]
    numbers: dict[str, int] = {}
    seq = [numbers.setdefault(folded[a:b], len(numbers)) for a, b in runs]
    middle = [numbers.get(p, -1) for p in parts[1:-1]]
    if -1 in middle:
        return []
    first, last = parts[0], parts[-1]
    k = len(middle)
    # Each place the runs between the first word and the last start at.
    if k:
        fail = [0] * k
        j = 0
        for i in range(1, k):
            while j and middle[i] != middle[j]:
                j = fail[j - 1]
            if middle[i] == middle[j]:
                j += 1
            fail[i] = j
        starts = []
        j = 0
        for i, x in enumerate(seq):
            while j and x != middle[j]:
                j = fail[j - 1]
            if x == middle[j]:
                j += 1
            if j == k:
                starts.append(i - k + 1)
                j = fail[j - 1]
    else:
        starts = list(range(1, len(seq)))
    found: list[tuple[int, int]] = []
    for at in starts:
        if at < 1 or at + k >= len(runs):
            continue
        a, b = runs[at - 1]
        start = b - len(first)
        if start < a or not folded.startswith(first, start):
            continue
        if not (_AFTER_NON_WORD.match(text, start) and _left_ok(text, start)):
            continue
        tail = runs[at + k][0]
        end = tail + len(last)
        if folded.startswith(last, tail) and _right_ok(text, end):
            found.append((start, end))
    return found


def _occurrences(part: str, folded: str) -> list[int]:
    """Every place ``part`` starts in ``folded``, overlapping or not, found
    by one Knuth-Morris-Pratt pass, so a text whose every place begins a
    near match (``!!!...?!`` against a run of ``!``) is read in time linear
    in the two, never compared again from each place."""
    if part not in folded:
        return []
    m = len(part)
    fail = [0] * m
    j = 0
    for i in range(1, m):
        while j and part[i] != part[j]:
            j = fail[j - 1]
        if part[i] == part[j]:
            j += 1
        fail[i] = j
    starts = []
    j = 0
    for i, ch in enumerate(folded):
        while j and ch != part[j]:
            j = fail[j - 1]
        if ch == part[j]:
            j += 1
        if j == m:
            starts.append(i - m + 1)
            j = fail[j - 1]
    return starts


def _spans(value: str, text: str) -> list[tuple[int, int]]:
    """Where ``value`` appears in ``text`` as whole tokens, case ignored as
    :mod:`re` ignores it (``İ`` is ``i``: :func:`_fold`). A value of one
    word is found by one pass over the text (:func:`_occurrences`), each
    place then kept where a token may start and end (:data:`_AFTER_NON_WORD`,
    :func:`_left_ok`, :func:`_right_ok`); a value of more by one pass over
    the text's runs (:func:`_phrase_spans`)."""

    parts = [_fold(p) for p in value.split()]
    if not parts or not text:
        return []
    folded = _fold(text)
    if len(parts) > 1:
        return _phrase_spans(text, folded, parts)
    (part,) = parts
    found: list[tuple[int, int]] = []
    for start in _occurrences(part, folded):
        if not (_AFTER_NON_WORD.match(text, start) and _left_ok(text, start)):
            continue
        end = start + len(part)
        if _right_ok(text, end):
            found.append((start, end))
    return found


# --- normalization by kind (after Flow's readback_values) -------------------

_CODE_SEPARATORS = re.compile(r"[\s\-./]+")
_CODE_PARTS = re.compile(r"[^\s\-./]+")
_STRICT_AMOUNT = re.compile(
    r"^(?P<pre>[$€£¥]|USD|CAD|EUR|GBP)?\s?(?P<open>\()?(?P<sign>[+-])?\s?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?|\d+,\d{2})"
    r"(?P<close>\))?\s?(?P<post>USD|CAD|EUR|GBP)?$",
    re.IGNORECASE | re.ASCII,
)
_PLAIN_NUMBER = re.compile(r"^[+-]?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$", re.ASCII)
_CURRENCY_NAMES = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY"}
#: A numeric token inside longer text: optional currency and sign, digits
#: with optional grouping and decimals, optional currency code.
_NUMERIC_TOKEN = re.compile(
    r"(?:[$€£¥]\s?)?[+-]?(?:[$€£¥]\s?)?\d+(?:,\d+)*(?:\.\d+)?"
    r"(?:\s?(?:USD|CAD|EUR|GBP)(?![A-Za-z]))?",
    re.ASCII,
)
_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%b %d, %Y",
    "%B %d, %Y",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d %Y",
    "%B %d %Y",
    "%d-%b-%Y",
    "%Y%m%d",
)
_DAY_MONTH = ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y")
_MONTH_DAY = ("%m/%d/%Y", "%m-%d-%Y", "%m.%d.%Y")
_ISO_WITH_TIME = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)?$"
)
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NUMERIC_DATE = re.compile(r"^\d{1,2}[/.\-]\d{1,2}[/.\-]\d{4}$")
_NAMED_DATE = re.compile(
    r"^(?:\d{1,2}[ -])?[A-Za-z]{3,9}\.?[ -]\d{1,2}(?:,)?[ -]\d{4}$|"
    r"^\d{1,2} [A-Za-z]{3,9} \d{4}$"
)
_MONEY = re.compile(
    r"^[$€£¥]\s?-?[\d,]+(\.\d+)?$|^-?[\d,]+(\.\d+)?\s?(USD|CAD|EUR|GBP)$", re.ASCII
)
_CODE_SHAPE = re.compile(r"^(?=.*\d)[A-Za-z0-9][A-Za-z0-9\-./#]*$")


def _text(value: str) -> str:
    return " ".join(value.lower().split())


def _code(value: str) -> str:
    return _CODE_SEPARATORS.sub("", value.lower())


def _code_edges(value: str) -> tuple[str, str]:
    text = value.strip()
    lead = re.match(r"^[\-./]*", text)
    trail = re.search(r"[\-./]*$", text)
    return (lead.group() if lead else "", trail.group() if trail else "")


def _same_code_layout(a: str, b: str) -> bool:
    """``AC1042`` is ``AC-1042``, but ``12-345`` is not ``123-45``."""

    if _code_edges(a) != _code_edges(b):
        return False
    parts_a = _CODE_PARTS.findall(a.lower())
    parts_b = _CODE_PARTS.findall(b.lower())
    if len(parts_a) < 2 or len(parts_b) < 2:
        return True
    return parts_a == parts_b


def _dates(value: str) -> set[date]:
    """Every calendar date ``value`` can mean (``03/04/2026`` means two)."""

    cleaned = " ".join(value.split())
    stamped = _ISO_WITH_TIME.match(cleaned)
    if stamped:
        cleaned = stamped.group(1)
    found: set[date] = set()
    for layout in _DATE_FORMATS + _DAY_MONTH + _MONTH_DAY:
        try:
            found.add(datetime.strptime(cleaned, layout).date())
        except ValueError:
            continue
    return found


def _amount(value: str) -> Optional[Decimal]:
    match = _STRICT_AMOUNT.match(value.strip())
    if match is None or bool(match["open"]) != bool(match["close"]):
        return None
    if match["pre"] and match["post"]:
        return None
    num = match["num"]
    if re.fullmatch(r"\d+,\d{2}", num):
        num = num.replace(",", ".")
    else:
        num = num.replace(",", "")
    try:
        amount = Decimal(num)
    except InvalidOperation:
        return None
    negative = match["sign"] == "-" or bool(match["open"])
    return -amount if negative else amount


def _currency(value: str) -> Optional[str]:
    match = _STRICT_AMOUNT.match(value.strip())
    if match is None:
        return None
    name = (match["pre"] or match["post"] or "").upper()
    return _CURRENCY_NAMES.get(name, name) or None


def _leading_zero(value: str) -> bool:
    return re.match(r"^\(?[$€£¥]?\s?[+-]?0\d", value.strip()) is not None


def infer_kind(value: str) -> _Resolved:
    """Guess a value's kind from clear shapes only; anything else is text.

    An ISO, numeric or month-name date is ``date``; an amount with a currency
    symbol or code is ``currency``; a plain number without a leading zero is
    ``number``; one token holding a digit (``MRN-104``, ``E11.9``, ``007``)
    is ``code``.
    """

    stripped = " ".join(str(value).split())
    if _ISO_DATE.match(stripped) or _NUMERIC_DATE.match(stripped):
        return "date"
    if _NAMED_DATE.match(stripped) and _dates(stripped):
        return "date"
    if _MONEY.match(stripped) and _amount(stripped) is not None:
        return "currency"
    if _PLAIN_NUMBER.match(stripped) and not _leading_zero(stripped):
        return "number"
    if " " not in stripped and _CODE_SHAPE.match(stripped):
        return "code"
    return "text"


def _resolve(kind: str, expected: str) -> _Resolved:
    if kind not in _KINDS:
        raise ValueError(f"unknown evidence kind: {kind!r}")
    if kind == "auto":
        return infer_kind(expected)
    return kind  # type: ignore[return-value]


# --- comparing one whole value ----------------------------------------------


def _same_number(observed: str, expected: str, kind: str) -> Verdict:
    if _leading_zero(observed) or _leading_zero(expected):
        # "007" is an identifier: its characters, not its value.
        return (
            Verdict.MATCH if observed.strip() == expected.strip() else Verdict.MISMATCH
        )
    want = _amount(expected)
    seen = _amount(observed)
    if want is None or seen is None:
        return Verdict.MISMATCH
    if kind == "number" and not _PLAIN_NUMBER.match(expected.strip()):
        if _currency(expected) is None:
            return Verdict.MISMATCH
    names = {_currency(observed), _currency(expected)} - {None}
    if seen != want or len(names) > 1:
        return Verdict.MISMATCH
    return Verdict.MATCH


def _compare_whole(observed: str, expected: str, kind: _Resolved) -> Verdict:
    """The whole of ``observed`` against ``expected``, normalized by kind."""

    if not observed.strip() or not expected.strip():
        return Verdict.MISMATCH
    if kind == "date":
        if _text(observed) == _text(expected):
            return Verdict.MATCH  # the same characters, however they read
        seen, want = _dates(observed), _dates(expected)
        if not seen or not want or not seen & want:
            return Verdict.MISMATCH
        # A read that can mean the expected date or another proves nothing.
        if len(seen) == 1 and len(want) == 1:
            return Verdict.MATCH
        return Verdict.AMBIGUOUS
    if kind in ("number", "currency"):
        return _same_number(observed, expected, kind)
    if kind == "code":
        seen_code, want_code = _code(observed), _code(expected)
        if (
            want_code
            and seen_code == want_code
            and _same_code_layout(observed, expected)
        ):
            return Verdict.MATCH
        return Verdict.MISMATCH
    if _text(observed) == _text(expected):
        return Verdict.MATCH
    return Verdict.MISMATCH


def _numeric_tokens(text: str) -> list[str]:
    """Every whole numeric token in ``text``: ``50`` in ``50 mg``, but not
    ``250`` in ``1,250.00`` or ``11`` in ``2026-11-29``."""

    return [token for token, _, _ in _numeric_spans(text)]


def _numeric_spans(text: str) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    for m in _NUMERIC_TOKEN.finditer(text):
        token, start, end = m.group(), m.start(), m.end()
        if (
            start > 0
            and end < len(text)
            and text[start - 1] == "("
            and text[end] == ")"
        ):
            token, start, end = f"({token})", start - 1, end + 1  # (250.00) is -250
        if (
            _left_ok(text, start)
            and _right_ok(text, end)
            and _amount(token) is not None
        ):
            out.append((token, start, end))
    return out


def _token_count(expected: str, text: str, kind: _Resolved) -> int:
    """How many times ``expected`` appears in ``text`` as whole tokens."""

    if kind in ("number", "currency"):
        return sum(
            1
            for tok in _numeric_tokens(text)
            if _same_number(tok, expected, kind).passes
        )
    if kind == "date":
        want = _dates(expected)
        tokens = sum(
            1
            for m in re.finditer(r"[^\W_]+(?:[-./][^\W_]+)*", text)
            if want & _dates(m.group())
        )
        return max(tokens, len(_spans(expected, text)))
    return len(_spans(expected, text))


def occurrences(expected: str, text: str, *, kind: EvidenceKind = "auto") -> int:
    """How many times ``expected`` appears in ``text`` as whole tokens.

    This locates a value; it never proves a field holds the value.
    """

    return _token_count(str(expected), str(text or ""), _resolve(kind, str(expected)))


# --- label binding ----------------------------------------------------------

#: Where a bound value ends: a line break, a pipe, a semicolon, a tab, two
#: spaces, or the next ``Label:`` / ``key=`` on the same line. A quoted value
#: ends at its closing quote.
_VALUE_END = re.compile(
    r"[\r\n|;\t]| {2,}|\s+(?=[A-Za-z_][\w./#-]*\s?[:=](?:\s|$|[^=\s]))"
)


def _label_pattern(label: str) -> Optional[re.Pattern[str]]:
    clean = " ".join(label.strip().rstrip(":=#").split())
    if not clean:
        return None
    body = r"\s+".join(re.escape(p) for p in clean.split())
    # "<label>: value", "<label> = value", "<label> # value", "<label>\tvalue",
    # '"<label>": "value"', or the label alone on its line with the value
    # below. Two spaces don't bind: a form heading row ("Policy Number  Submit")
    # would bind its next heading.
    return re.compile(
        rf"(?<![\w-]){body}(?![\w-])"
        r"(?:[\"']?[ \t]*[:=#][ \t]*|\t[ \t]*|[ \t]*\n[ \t]*)",
        re.IGNORECASE,
    )


#: Where a field starts: a line break, ``|``, ``;``, a tab, or a JSON key
#: after ``{`` or ``",``.
_HARD_SEPARATOR = re.compile(r"[\n\r|;\t]|\{|[\"'][ \t]*,")
#: A whole earlier field in a cell: a separator, then a value.
_FIELD_CELL = re.compile(r"[:=#][ \t]*[^\s:=#]")


def _field_start(text: str, start: int) -> bool:
    """Whether a label at ``start`` begins a field.

    Only punctuation may come between the last hard separator (a line break,
    ``|``, ``;``, a tab, or a JSON key's ``{`` / ``",``) and the label.
    Anything else may be a modifier: ``Previous Patient ID:``, ``Error:
    Claim ID:``, and also ``Name: Jane Doe Previous MRN:``, where the text
    can't tell the end of one value from a modifier on the next label. So a
    single-line ``Patient: X DOB: Y`` doesn't bind ``DOB``. After ``|``,
    ``;`` or a tab, the cell before must be empty or a whole field (``Name:
    Jane | MRN:``): a bare word (``Previous | MRN:``) or a heading with no
    value (``Previous: | MRN:``) may name the next cell's record.
    """

    seps = list(_HARD_SEPARATOR.finditer(text, 0, start))
    seg_start = seps[-1].end() if seps else 0
    if re.search(r"[^\W_]", text[seg_start:start]):
        return False
    if seps and seps[-1].group() in "|;\t":
        cell_start = seps[-2].end() if len(seps) > 1 else 0
        cell = text[cell_start : seps[-1].start()]
        if re.search(r"[^\W_]", cell) and not _FIELD_CELL.search(cell):
            return False  # "Previous | MRN: MRN-1", "Previous: | MRN: MRN-1"
    return True


def _bound_values(text: str, label: str) -> list[str]:
    pattern = _label_pattern(label)
    if pattern is None or not text:
        return []
    values: list[str] = []
    for m in pattern.finditer(text):
        if not _field_start(text, m.start()):
            continue
        if "\n" in m.group():
            # The label alone on its line, the value on the next one.
            line_start = text.rfind("\n", 0, m.start()) + 1
            if text[line_start : m.start()].strip():
                continue
        rest = text[m.end() :]
        if rest[:1] in ('"', "'") and rest.find(rest[0], 1) > 0:
            value = rest[1 : rest.find(rest[0], 1)].strip()  # a quoted value
        else:
            end = _VALUE_END.search(rest)
            value = (rest[: end.start()] if end else rest).strip()
        if value:
            values.append(value)
    return values


#: Words that may follow a number in its field: units of measure, count and
#: time, and currency codes. Nothing else may share the field with the value.
_UNITS = frozenset(
    {
        "mg", "mcg", "ug", "µg", "g", "kg", "lb", "lbs", "oz", "ml", "l", "dl",
        "cc", "u", "iu", "unit", "units", "mmol", "meq", "%", "tab", "tabs",
        "tablet", "tablets", "cap", "caps", "capsule", "capsules", "dose",
        "doses", "puff", "puffs", "drop", "drops", "h", "hr", "hrs", "hour",
        "hours", "min", "mins", "minute", "minutes", "d", "day", "days", "wk",
        "week", "weeks", "mo", "month", "months", "yr", "yrs", "year", "years",
        "mm", "cm", "m", "km", "in", "ft", "m2", "mmhg", "bpm", "ea", "each",
        "usd", "cad", "eur", "gbp",
    }
)  # fmt: skip


def _units_only(rest: str) -> bool:
    """Whether ``rest`` holds only unit words (``mg``, ``mg/dL``, ``USD``)."""

    rest = rest.strip()
    if rest.endswith("."):
        rest = rest[:-1]
    return all(
        part in _UNITS for tok in rest.lower().split() for part in tok.split("/")
    )


def _compare_bound(bound: str, expected: str, kind: _Resolved) -> Verdict:
    """One bound value against ``expected``: the value and nothing more,
    except unit words after a number."""

    if kind in ("number", "currency"):
        numbers = _numeric_spans(bound)
        if not numbers:
            return Verdict.MISMATCH
        verdicts = [_same_number(tok, expected, kind) for tok, _, _ in numbers]
        if len(numbers) > 1:
            return Verdict.AMBIGUOUS if Verdict.MATCH in verdicts else Verdict.MISMATCH
        _, start, end = numbers[0]
        if verdicts[0] is Verdict.MATCH and not _units_only(
            bound[:start] + " " + bound[end:]
        ):
            # "5 mg was not saved", "<5", "250.00 CR", "250.00-".
            return Verdict.AMBIGUOUS
        return verdicts[0]
    whole = _compare_whole(bound, expected, kind)
    if whole is not Verdict.MISMATCH:
        return whole
    if kind == "code" and len(expected.split()) == 1:
        # "CLM-1." is the code; "CLM-1 not found" or "MRN-104 (Jane Doe)" is
        # the code and something else in the field.
        first, *rest = bound.split()
        verdict = _compare_whole(first.strip(".,:;!?()[]{}\"'"), expected, kind)
        if verdict is Verdict.MATCH and rest:
            return Verdict.AMBIGUOUS
        if verdict is Verdict.MATCH:
            return verdict
    if _token_count(expected, bound, kind):
        return Verdict.AMBIGUOUS  # "Jane Sample (not this patient)"
    return Verdict.MISMATCH


# --- public API -------------------------------------------------------------


def evaluate_field(
    expected: str,
    observed_text: str,
    *,
    label: Optional[str] = None,
    kind: EvidenceKind = "auto",
) -> FieldEvidence:
    """Judge one expected value against observed text, with the basis.

    See the module docstring for the rules. ``observed_text`` may be one
    field's read or a whole page.
    """

    expected = str(expected if expected is not None else "")
    observed = str(observed_text if observed_text is not None else "")
    resolved = _resolve(kind, expected)
    if not expected.strip():
        return FieldEvidence(Verdict.MISMATCH, "absent", resolved)
    if label is not None and label.strip():
        bound = _bound_values(observed, label)
        if bound:
            verdicts = {_compare_bound(b, expected, resolved) for b in bound}
            if verdicts == {Verdict.MATCH}:
                verdict = Verdict.MATCH
            elif len({_text(b) for b in bound}) > 1:
                verdict = Verdict.AMBIGUOUS  # one label, two values
            elif Verdict.AMBIGUOUS in verdicts:
                verdict = Verdict.AMBIGUOUS
            else:
                verdict = Verdict.MISMATCH
            return FieldEvidence(verdict, "label", resolved, tuple(bound))
    whole = _compare_whole(observed, expected, resolved)
    if whole is not Verdict.MISMATCH:
        return FieldEvidence(whole, "whole", resolved)
    if _token_count(expected, observed, resolved):
        return FieldEvidence(Verdict.AMBIGUOUS, "contained", resolved)
    return FieldEvidence(Verdict.MISMATCH, "absent", resolved)


def match_field(
    expected: str,
    observed_text: str,
    *,
    label: Optional[str] = None,
    kind: EvidenceKind = "auto",
) -> Verdict:
    """``MATCH``, ``MISMATCH`` or ``AMBIGUOUS``; only ``MATCH`` may pass."""

    return evaluate_field(expected, observed_text, label=label, kind=kind).verdict


#: A question, a modal or future form, a condition, or a request: the phrase
#: is asked about, required or expected, not stated as done.
_MODAL = re.compile(
    r"\?|\b(?:should|will|would|shall|must|can|could|may(?!\s+\d)|might|need|needs|"
    r"needed|to be|are you sure|going to|about to|ready to|pending|awaiting|"
    r"waiting|required|requires|please|if|once|when|unless|until)\b",
    re.IGNORECASE,
)
_NEGATION = re.compile(
    r"\b(?:not|no|never|none|nothing|cannot|unable|fail|fails|failed|failure|"
    r"without|error|errors|missing|invalid|rejected|denied|declined|void|"
    r"voided|cancelled|canceled|reverted|rolled back|undone|discarded|aborted|"
    r"draft|by another|undo|previously|before|outbox|queued)\b|n't\b|\b0\s+(?:of|records?|items?|rows?|changes?)\b",
    re.IGNORECASE,
)
#: ``No.`` / ``No:`` / ``No #`` as the abbreviation of number, not a negation.
_NUMBER_ABBREVIATION = re.compile(r"\bno\b\.?(?=\s*[:#=.]|\.)", re.IGNORECASE)


def _abbreviations(text: str) -> str:
    return _NUMBER_ABBREVIATION.sub("number", text)


def has_negation_or_modal(text: str) -> bool:
    """Whether ``text`` holds a negation or failure word (``not``, ``Error``,
    ``rejected``, ``void``), or a question, modal, future or conditional form
    (``?``, ``will``, ``pending``, ``if``). ``No.`` meaning number doesn't
    count."""

    cleaned = _abbreviations(str(text or ""))
    return bool(_NEGATION.search(cleaned) or _MODAL.search(cleaned))


_CONTROL = re.compile(r"\b(?:confirm|cancel|ok|sign|yes)\b", re.IGNORECASE)


def _line_bounds(text: str, pos: int) -> tuple[int, int]:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    return start, (len(text) if end == -1 else end)


def _neighbour(text: str, line_start: int, line_end: int, up: bool) -> str:
    if up:
        if line_start == 0:
            return ""
        prev_start, _ = _line_bounds(text, line_start - 1)
        return text[prev_start : line_start - 1]
    if line_end >= len(text):
        return ""
    _, next_end = _line_bounds(text, line_end + 1)
    return text[line_end + 1 : next_end]


def phrase_affirmed(before_text: str, after_text: str, phrase: str) -> Verdict:
    """Whether ``after_text`` affirms ``phrase`` as a new, plain statement.

    ``MATCH`` only when the phrase is absent from ``before_text``, present in
    ``after_text`` as whole tokens, and every appearance is a statement: no
    question mark, modal or future form, or negation on its line or the lines
    next to it, no control label (``Confirm``, ``Cancel``, ``OK``, ``Sign``,
    ``Yes``) on those lines, and no negation or failure word on any line of
    ``after_text`` that isn't in ``before_text`` (``Saved`` then ``Error:
    record locked``).
    """

    before = str(before_text or "")
    after = str(after_text or "")
    if not str(phrase or "").strip():
        return Verdict.MISMATCH
    if _spans(phrase, before):
        return Verdict.AMBIGUOUS  # already there: it doesn't show this commit
    spans = _spans(phrase, after)
    if not spans:
        return Verdict.MISMATCH
    for start, end in spans:
        line_start, line_end = _line_bounds(after, start)
        same_line = after[line_start:start] + " " + after[end:line_end]
        above = _neighbour(after, line_start, line_end, up=True)
        below = _neighbour(after, line_start, line_end, up=False)
        for context in (same_line, above, below):
            if has_negation_or_modal(context) or _CONTROL.search(context):
                return Verdict.AMBIGUOUS
    old_lines = {_text(line) for line in before.splitlines()}
    for line in after.splitlines():
        if _text(line) not in old_lines and _NEGATION.search(_abbreviations(line)):
            return Verdict.AMBIGUOUS  # a failure shown with the phrase
    return Verdict.MATCH
