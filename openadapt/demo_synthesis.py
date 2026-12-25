"""Write a single-record program from demonstrations, then run it over a worklist.

A person demonstrates a record-by-record task a few times and says in plain
words what they do. This module turns that into a short Python function,
``process_record(record, ctx)``, that handles one worklist row, and runs it
over the rest of the worklist without a model in the loop.

The parts, in the order data flows through them:

* :class:`FormatPreservingPhiShifter` replaces every patient name, identifier
  and free-text body in the demonstration traces with surrogates, and moves
  every date (and the reference "today") by one secret whole number of weeks
  into the past. Weekdays, date order and the gaps between dates survive.
* :class:`TraceSynthesizer` sends only the shifted traces, the narration and
  the input/output schema to a code-writing model. Every outbound byte first
  passes ``openadapt_kernel.egress_guard.LocalEgressGuard``. The returned
  program must pass :func:`verify_record_program_ast` and a leave-one-out
  replay on a demonstration the model never saw.
* The program calls a small kernel (:class:`PlaywrightAnchorKernel`) by
  anchor id. Every step goes through :func:`step_with_interrupts`, which
  answers known pop-up dialogs from a ``LivingBranchTable`` and stops on any
  dialog it has not been taught. :func:`collect_paginated` reads a paged
  list with per-page freshness, identity and stale-clipboard checks.
  :func:`collect_list_and_detail` opens each item of a paged list, reads its
  detail page and returns to the same list page before moving on.
* :class:`BatchQueueRunner` walks a CSV worklist. Each row is claimed through
  ``SharedWorkLease``, starts from :func:`recover_home_state`, gets an Ed25519
  receipt from ``openadapt.wrap``, and is committed only after its result file
  is written. When a row stops on an unseen dialog, :class:`CrystallizationLoop`
  asks a person once, splices the answer into the branch table, re-checks every
  dialog seen so far, and the batch continues with no model calls.

The worklist loop, the lease and home-state recovery stay outside the
synthesized program on purpose: a model writes only what one record needs.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import contextvars
import csv
import dataclasses
import datetime as dt
import functools
import hashlib
import hmac
import importlib.metadata
import json
import keyword
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, Protocol

from openadapt.transducer_concurrency import (
    ClaimDecision,
    LeaseState,
    SharedWorkLease,
    canonical_item_key,
)

# ---------------------------------------------------------------------------
# Escalation and bounded loops
# ---------------------------------------------------------------------------


class Escalation(Exception):
    """A record stopped and needs a person.

    ``code`` and ``detail`` are zero-PHI. ``snapshot`` may hold local screen
    data (for example the dialog that was not recognised) and never leaves the
    machine.
    """

    def __init__(self, code: str, detail: str = "", snapshot: Any = None) -> None:
        self.code = code
        self.detail = detail
        self.snapshot = snapshot
        super().__init__(f"{code}: {detail}" if detail else code)


class LoopGuard:
    """Iterate at most ``max_iters`` times; asking for one more escalates."""

    def __init__(self, max_iters: int) -> None:
        if not isinstance(max_iters, int) or max_iters < 1:
            raise ValueError("max_iters must be a positive int")
        self.max_iters = max_iters

    def __iter__(self) -> Iterator[int]:
        for i in range(self.max_iters):
            yield i
        raise Escalation("LOOP_GUARD_EXCEEDED", f"max_iters={self.max_iters}")


def loop_guard(max_iters: int) -> LoopGuard:
    """The only way a synthesized program may loop without a finite list."""
    return LoopGuard(max_iters)


# ---------------------------------------------------------------------------
# Typed parameters
# ---------------------------------------------------------------------------

#: Dates in MM/DD/YYYY. ``O`` and ``o`` are accepted where a digit belongs,
#: because OCR often reads a zero as the letter O.
DATE_RE = re.compile(r"(?<![\w/])([0-9Oo]{1,2})/([0-9Oo]{1,2})/([0-9Oo]{4})(?![\w/])")
DATE_FORMAT = "%m/%d/%Y"


def _ocr_digits(text: str) -> str:
    return text.replace("O", "0").replace("o", "0")


@dataclass(frozen=True, order=True)
class DateParam:
    """A calendar date a program may compare, shift and format."""

    value: dt.date

    @classmethod
    def parse(cls, text: str) -> DateParam:
        match = DATE_RE.fullmatch(str(text).strip())
        if match is None:
            raise ValueError("not an MM/DD/YYYY date")
        month, day, year = (int(_ocr_digits(g)) for g in match.groups())
        return cls(dt.date(year, month, day))

    def shift_days(self, days: int) -> DateParam:
        return DateParam(self.value + dt.timedelta(days=int(days)))

    def strftime(self, fmt: str) -> str:
        return self.value.strftime(fmt)

    def __str__(self) -> str:
        return self.value.strftime(DATE_FORMAT)


@dataclass(frozen=True)
class NameParam:
    """A person's name split into ``last`` and ``first``."""

    last: str
    first: str

    @classmethod
    def parse(cls, text: str) -> NameParam:
        """Parse ``"LAST, FIRST"``."""
        last, sep, first = str(text).partition(",")
        if not sep or not last.strip() or not first.strip():
            raise ValueError("expected 'LAST, FIRST'")
        return cls(" ".join(last.split()), " ".join(first.split()))

    @classmethod
    def coerce(cls, value: Any) -> NameParam:
        """Accept a NameParam, a ``{"last", "first"}`` mapping or ``"LAST, FIRST"``."""
        if isinstance(value, NameParam):
            return value
        if isinstance(value, Mapping):
            return cls.parse(f"{value.get('last', '')}, {value.get('first', '')}")
        return cls.parse(value)

    def __str__(self) -> str:
        return f"{self.last}, {self.first}"


class RecordView:
    """Read-only attribute view of one typed worklist row."""

    def __init__(self, fields: Mapping[str, Any]) -> None:
        object.__setattr__(self, "_fields", dict(fields))

    def __getattr__(self, name: str) -> Any:
        try:
            return self._fields[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("records are read-only")

    def as_dict(self) -> dict[str, Any]:
        return dict(self._fields)


#: Field types an input schema may use.
INPUT_TYPES = ("label", "identifier", "name", "date", "date_list")


def parse_record(row: Mapping[str, str], input_schema: Mapping[str, str]) -> RecordView:
    """Turn one CSV row into a :class:`RecordView` using the input schema."""
    fields: dict[str, Any] = {}
    for key, kind in input_schema.items():
        raw = str(row.get(key, "")).strip()
        if kind in ("label", "identifier"):
            fields[key] = raw
        elif kind == "name":
            fields[key] = NameParam.parse(raw)
        elif kind == "date":
            fields[key] = DateParam.parse(raw)
        elif kind == "date_list":
            fields[key] = [DateParam.parse(p) for p in raw.split(";") if p.strip()]
        else:
            raise ValueError(f"unknown input type {kind!r}")
    return RecordView(fields)


def record_to_json(
    record: RecordView, input_schema: Mapping[str, str]
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, kind in input_schema.items():
        value = getattr(record, key)
        if kind == "name":
            out[key] = {"last": value.last, "first": value.first}
        elif kind == "date":
            out[key] = str(value)
        elif kind == "date_list":
            out[key] = [str(v) for v in value]
        else:
            out[key] = value
    return out


def canonical_json(value: Any) -> str:
    """The one serialization used for outputs, digests and the wire."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------------------
# Format-preserving PHI shifter
# ---------------------------------------------------------------------------

#: Words that are names for some people but also ordinary words on clinical
#: screens. A real name token in this set is not replaced when it stands alone
#: in free text (it carries no identity there), and no surrogate uses one.
COLLISION_WORDS = frozenset(
    "january february march april may june july august september october "
    "november december monday tuesday wednesday thursday friday saturday sunday "
    "ward long short bill mark will grant page rose hope faith joy chase gray "
    "grey white black green brown young king note chart close open review "
    "patient doctor nurse care plan home rich frank art sue jack penny bob "
    "dawn summer winter river hunter carter mason major minor".split()
)

_SURROGATE_LAST = (
    "Abernathy Bellweather Castellan Dunmore Elsworth Farrington Galloway "
    "Harrowgate Isherwood Jessop Kettering Lindqvist Marchetti Northcott "
    "Oakhurst Pemberton Quillfeather Ravensworth Sutcliffe Thistlewood "
    "Underhill Vantongeren Wexford Yardley Zellweger Ashcombe Blackwood "
    "Cranbrook Davenhall Eastwick Fairbairn Glenister Holloway Inglewood "
    "Jardine Kingsley Lockwood Merriweather Netherby Ormsby Prendergast "
    "Rochester Saltonstall Templeton Upshaw Vickery Whitlock Yelverton"
).split()

_SURROGATE_FIRST = (
    "Adelind Barnaby Corisande Desmond Evadne Fenwick Gwendolyn Hollis "
    "Isolde Jasper Kerensa Leopold Marisol Neville Octavia Percival Quintessa "
    "Rosalind Sebastian Theodora Ulric Vivienne Wendeline Xavian Yolanda "
    "Zebulon Anselm Briallen Cosimo Delphine Emrys Florian Genevra Horatio "
    "Ignatius Juniper Lysander Melisande Niamh Orsino Philippa Ramsay Seraphina"
).split()

#: One word of a name, in any script: letters, with apostrophes inside.
_NAME_PART_RE = re.compile(r"[^\W\d_](?:[^\W\d_]|')*")
_NOT_LETTER_BEFORE = r"(?<![^\W\d_])"
_NOT_LETTER_AFTER = r"(?![^\W\d_])"

#: Dates in shapes other than MM/DD/YYYY: ISO and year-first forms, and
#: dashed or dotted day-month-year. Never sent and never hardcoded.
OTHER_DATE_RE = re.compile(
    r"(?<![\w/.-])(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-.]\d{1,2}[-.]\d{2,4})"
    # A time may follow straight after the day ("2025-04-12T10:30") and a
    # sentence may end on the date ("2025-04-12.").
    r"(?!\d)(?![/.-]\d)(?:(?=T\d)|(?![^\W\d_]))"
)
#: Digit groups joined by separators ("12-34-56", "12 34 56"): an identifier
#: written in parts, never a count.
_DIGIT_GROUPS_RE = re.compile(r"(?<![\w])\d+(?:[\s./:,-]+\d+)+(?![\w])")
_URL_RE = re.compile(r"(?:\b[a-z][a-z0-9+.-]*://|\bwww\.)\S+|\S+@\S+\.\w+", re.I)
_VET_TOKEN_RE = re.compile(r"<OPAQUE_\d+>|\w+")


def _hmac_int(secret: bytes, *parts: str) -> int:
    digest = hmac.new(secret, "|".join(parts).encode("utf-8"), hashlib.sha256)
    return int.from_bytes(digest.digest()[:8], "big")


def _match_case(template: str, word: str) -> str:
    if template.isupper():
        return word.upper()
    if template.islower():
        return word.lower()
    return word[:1].upper() + word[1:].lower()


class FormatPreservingPhiShifter:
    """Replace names, identifiers and free text, and shift dates, in traces.

    The date offset is ``-7 * k`` days for a secret ``k`` in ``1..max_weeks``,
    so it is never zero, never moves a date forward and keeps weekdays.
    ``TODAY_REF`` moves by the same offset, so "within N days of today" logic
    still holds on shifted data. Names keep their shape: a hyphenated last name
    maps to a hyphenated surrogate, a two-word first name to two words, and
    upper case stays upper case. Identifiers map to digit strings of the same
    length (letters to letters, digits to digits). Free text becomes
    ``<OPAQUE_n>``.

    Once ``vocabulary`` is set, text a person wrote (narration, descriptions)
    goes through :meth:`vet_text`: after names, identifiers and dates are
    replaced, every remaining word that is not in that fixed vocabulary or
    among this shifter's own surrogates becomes ``<OPAQUE_n>``. Text read
    from the screen goes through :meth:`vet_screen_text`, which keeps a value
    only when it is known whole and otherwise replaces all of it. Nothing
    read from the screen or typed by a person ever enters the allowed
    vocabulary.
    """

    def __init__(
        self,
        secret: bytes | None = None,
        *,
        today_ref: dt.date,
        max_weeks: int = 52,
    ) -> None:
        # No secret: 32 random bytes for this session only, kept in memory.
        if secret is None:
            secret = secrets.token_bytes(32)
        if len(secret) < 16:
            raise ValueError("secret must be at least 16 bytes")
        self._secret = secret
        weeks = 1 + _hmac_int(secret, "date-offset") % max_weeks
        self.offset_days = -7 * weeks
        self.today_ref = DateParam(today_ref)
        self._name_map: dict[tuple[str, str], str] = {}
        self._used_surrogates: set[tuple[str, str]] = set()
        self._ident_map: dict[str, str] = {}
        self._opaque: dict[str, str] = {}
        self._known_names: list[NameParam] = []
        self._out_tokens: set[str] = set()
        #: Whole values this shifter produced: shifted dates and identifiers.
        self._out_values: set[str] = set()
        #: Surrogate name words this shifter produced.
        self._surrogate_tokens: set[str] = set()
        #: Developer-declared values a screen label may equal exactly.
        self.allowed_labels: frozenset[str] = frozenset()
        #: Fixed words free text may keep; None leaves text unvetted.
        self.vocabulary: frozenset[str] | None = None

    # -- primitives -------------------------------------------------------
    @property
    def shifted_today(self) -> DateParam:
        return self.shift_date(self.today_ref)

    def shift_date(self, date: DateParam) -> DateParam:
        shifted = date.shift_days(self.offset_days)
        self._out_tokens.update(re.findall(r"\w+", str(shifted)))
        self._out_values.add(str(shifted))
        return shifted

    def _surrogate_part(self, role: str, part: str) -> str:
        key = (role, part.casefold())
        if key not in self._name_map:
            pool = _SURROGATE_LAST if role == "last" else _SURROGATE_FIRST
            start = _hmac_int(self._secret, role, part.casefold())
            for i in range(len(pool)):
                cand = pool[(start + i) % len(pool)]
                if (role, cand) not in self._used_surrogates:
                    break
            else:
                cand = pool[start % len(pool)] + pool[(start // 7) % len(pool)].lower()
            self._used_surrogates.add((role, cand))
            self._name_map[key] = cand
        out = _match_case(part, self._name_map[key])
        self._out_tokens.add(out)
        self._surrogate_tokens.add(out.casefold())
        return out

    def _shift_name_part(self, role: str, text: str) -> str:
        """Replace every letter run with a surrogate and every digit run too.

        A chart number typed next to a surname ("Smith 48291") is shifted as
        an identifier; it never survives or becomes approved output.
        """
        shifted = _NAME_PART_RE.sub(
            lambda m: self._surrogate_part(role, m.group(0)), text
        )
        return re.sub(r"\d+", lambda m: self.shift_identifier(m.group(0)), shifted)

    def shift_name(self, name: NameParam) -> NameParam:
        self.register_name(name)
        return NameParam(
            self._shift_name_part("last", name.last),
            self._shift_name_part("first", name.first),
        )

    def register_name(self, name: NameParam) -> None:
        if name not in self._known_names:
            self._known_names.append(name)
        # Digits inside a name are an identifier wherever else they appear.
        for run in re.findall(r"\d+", f"{name.last} {name.first}"):
            self.shift_identifier(run)

    def shift_identifier(self, text: str) -> str:
        """Replace every digit with a digit and every letter with a letter."""
        raw = str(text).strip()
        if not raw:
            return raw
        if raw not in self._ident_map:
            stream = b""
            block = 0
            while len(stream) < len(raw):
                stream += hmac.new(
                    self._secret, f"ident|{block}|{raw}".encode(), hashlib.sha256
                ).digest()
                block += 1
            chars = []
            for c, b in zip(raw, stream):
                if c.isdigit():
                    chars.append(str(b % 10))
                elif c.isalpha():
                    letter = chr(ord("a") + b % 26)
                    chars.append(letter.upper() if c.isupper() else letter)
                else:
                    chars.append(c)
            if chars == list(raw):
                # The stream may map a short run ("7", "42") to itself. Move
                # the first digit or letter one step so no value survives.
                for i, c in enumerate(chars):
                    if c.isdigit():
                        chars[i] = str((int(c) + 1) % 10)
                        break
                    if c.isalpha():
                        base = ord("A") if c.isupper() else ord("a")
                        chars[i] = chr(base + (ord(c.lower()) - ord("a") + 1) % 26)
                        break
                else:
                    # Punctuation only ("---"): no digit or letter to move,
                    # so a stream letter follows and the value still changes.
                    chars.append(chr(ord("a") + stream[0] % 26))
            out = "".join(chars)
            self._ident_map[raw] = out
            self._out_tokens.update(re.findall(r"\w+", out))
            self._out_values.add(out)
        return self._ident_map[raw]

    def shift_number(self, value: int | float) -> str:
        """A number found where no type says what it is, shifted as an identifier."""
        return self.shift_identifier(str(value))

    def opaque(self, text: str) -> str:
        key = hmac.new(
            self._secret, f"opaque|{text}".encode("utf-8"), hashlib.sha256
        ).hexdigest()
        if key not in self._opaque:
            self._opaque[key] = f"<OPAQUE_{len(self._opaque) + 1}>"
        return self._opaque[key]

    def shift_text(self, text: str) -> str:
        """Shift dates and replace registered names and identifiers in free text."""
        out = DATE_RE.sub(
            lambda m: str(self.shift_date(DateParam.parse(m.group(0)))), text
        )
        for raw, sub in sorted(self._ident_map.items(), key=lambda kv: -len(kv[0])):
            if re.search(r"\w", raw):
                # A punctuation-only identifier would rewrite every slash
                # or dash in free text, dates included.
                out = out.replace(raw, sub)
        for name in sorted(self._known_names, key=lambda n: -len(str(n))):
            # A value that is exactly a name part is a name field, even when
            # the part is an ordinary word such as "May".
            for role, part in (("last", name.last), ("first", name.first)):
                if out.strip().casefold() == part.casefold():
                    return self._shift_name_part(role, out)
            # Both parts joined in either order are always replaced: "WARD,
            # MAY", "May Ward", "WARD-MAY", "may_ward", "WARD/MAY". A join is a
            # comma, spaces, or one run of a single joining mark, so a sentence
            # break ("in May. Ward round") is not a join.
            last = _NAME_PART_RE.findall(name.last)
            first = _NAME_PART_RE.findall(name.first)
            last_set = {t.casefold() for t in last}
            sep = r"(?:\s*,\s*|\s+|-+|_+|/+|\.+|\|+)"

            def joined(m: re.Match[str], last_set: set[str] = last_set) -> str:
                return _NAME_PART_RE.sub(
                    lambda t: self._surrogate_part(
                        "last" if t.group(0).casefold() in last_set else "first",
                        t.group(0),
                    ),
                    m.group(0),
                )

            if last and first:
                a = sep.join(map(re.escape, last))
                b = sep.join(map(re.escape, first))
                for pattern in (f"{a}{sep}{b}", f"{b}{sep}{a}"):
                    out = re.sub(
                        _NOT_LETTER_BEFORE + pattern + _NOT_LETTER_AFTER,
                        joined,
                        out,
                        flags=re.I,
                    )
            # A lone token is replaced only when it is not an ordinary word.
            for role, tokens in (("last", last), ("first", first)):
                for token in tokens:
                    if token.casefold() in COLLISION_WORDS:
                        continue
                    out = re.sub(
                        _NOT_LETTER_BEFORE + re.escape(token) + _NOT_LETTER_AFTER,
                        lambda m, r=role: self._surrogate_part(r, m.group(0)),
                        out,
                        flags=re.I,
                    )
        return out

    def vet_text(self, text: str, *, max_words: int | None = None) -> str:
        """Shift ``text``, then keep only vetted words; everything else is opaque.

        For text a person wrote (narration, descriptions). URLs, e-mail
        addresses, dates in shapes the shifter does not move and digit groups
        joined by separators are replaced whole. Text longer than
        ``max_words`` words is a note and is replaced whole.
        """
        out = self.shift_text(str(text))
        if self.vocabulary is None:
            return out
        if max_words is not None and len(re.findall(r"\w+", out)) > max_words:
            return self.opaque(text)
        out = _URL_RE.sub(lambda m: self.opaque(m.group(0)), out)
        out = OTHER_DATE_RE.sub(lambda m: self.opaque(m.group(0)), out)
        out = _DIGIT_GROUPS_RE.sub(
            lambda m: (
                m.group(0)
                if m.group(0) in self._out_values
                else self.opaque(m.group(0))
            ),
            out,
        )
        vocab = self.vocabulary
        produced = {t.casefold() for t in self._out_tokens}

        def keep(m: re.Match[str]) -> str:
            token = m.group(0)
            low = token.casefold()
            if token.isdigit() and len(token) <= 2:
                # "minus 7 days": a lone small count, too short to identify.
                self._out_tokens.add(token)
                return token
            if (
                token.startswith("<")
                or low in vocab
                or low in produced
                or ("_" in low and all(p in vocab for p in low.split("_") if p))
            ):
                return token
            return self.opaque(token)

        return _VET_TOKEN_RE.sub(keep, out)

    def vet_screen_text(self, text: str) -> str:
        """Shift text read from the screen; keep it only if it is known whole.

        A screen label survives only as: a developer-declared value
        (``allowed_labels``), one structural word with no digits, a whole
        value this shifter produced (a shifted date or identifier), or
        surrogate name words. Anything else, such as a short note made of
        ordinary words or a grouped number like ``12-34-56``, becomes one
        ``<OPAQUE_n>``.
        """
        out = self.shift_text(str(text))
        if self.vocabulary is None:
            return out
        norm = " ".join(out.split())
        if not norm:
            return out
        if norm.casefold() in self.allowed_labels or norm in self._out_values:
            return out
        tokens = re.findall(r"\w+", norm)
        if (
            len(tokens) == 1
            and re.fullmatch(r"\w+", norm)
            and not any(c.isdigit() for c in norm)
            and norm.casefold() in self.vocabulary
        ):
            return out
        if tokens and all(
            t.casefold() in self._surrogate_tokens and not any(c.isdigit() for c in t)
            for t in tokens
        ):
            return out
        return self.opaque(text)

    # -- typed values -----------------------------------------------------
    def register(self, value: Any, kind: str) -> None:
        """First pass: learn which values are names and identifiers."""
        if kind == "name":
            self.register_name(NameParam.coerce(value))
        elif kind == "identifier" and str(value).strip():
            self.shift_identifier(str(value))

    def shift_value(self, value: Any, kind: str) -> Any:
        if value is None or value == "":
            return value
        if kind == "name":
            name = NameParam.coerce(value)
            shifted = self.shift_name(name)
            if isinstance(value, Mapping):
                return {"last": shifted.last, "first": shifted.first}
            return str(shifted) if isinstance(value, str) else shifted
        if kind == "date":
            return str(self.shift_date(DateParam.parse(str(value))))
        if kind == "date_list":
            return [self.shift_value(v, "date") for v in value]
        if kind == "identifier":
            return self.shift_identifier(str(value))
        if kind == "free_text":
            return self.opaque(str(value))
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return self.shift_number(value)
        # Labels and any other untyped value come from the screen.
        return self.vet_screen_text(str(value))

    def note_structural_number(self, value: int) -> None:
        """Allow a small layout number, such as the row index a person clicked."""
        self._out_tokens.add(str(int(value)))

    def output_vocabulary(self) -> frozenset[str]:
        """Tokens this shifter produced. Real values never enter this set."""
        return frozenset(self._out_tokens)


# ---------------------------------------------------------------------------
# Anchor catalog and traces
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnchorSpec:
    """One control a program may use, as recorded in the demonstrations."""

    anchor_id: str
    selector: str
    kind: str = "control"
    description: str = ""
    #: For tables: column header -> value type (name, identifier, date, label).
    columns: Mapping[str, str] = field(default_factory=dict)
    #: Value type of text read from this anchor.
    value_type: str = "label"
    #: Clicking this control sends a write (Save, Submit, Sign). After it, a
    #: row is never re-run from the start.
    commits: bool = False
    #: Field labels the app prints inside this identity header ("MRN"). OCR
    #: may run a label into its neighbors ("MARENMRN4471029"); only a
    #: declared label is split out, and never after a digit or when it
    #: already shows as a word of its own.
    identity_labels: tuple[str, ...] = ()


#: Messages an app shows when it refuses an action. A visible one that is not
#: a catalog anchor and not inside a dialog halts the row.
DEFAULT_ERROR_SELECTOR = (
    "[role='alert'], .alert-danger, .alert-error, .error, .error-message, "
    ".errors, .validation-error, .invalid-feedback, [aria-invalid='true']"
)


def _label_tuple(value: Any) -> tuple[str, ...]:
    """``identity_labels`` from JSON: one label or a list of them."""
    if isinstance(value, str):
        return (value,)
    return tuple(str(label) for label in value)


@dataclass
class AnchorCatalog:
    """Anchors seen in the demonstrations plus the dialog and recovery layout."""

    portal_origin: str
    anchors: dict[str, AnchorSpec]
    modal_selector: str
    modal_text_selector: str
    modal_option_selector: str
    home_anchor: str
    close_anchors: tuple[str, ...] = ()
    error_selector: str = DEFAULT_ERROR_SELECTOR

    def __contains__(self, anchor_id: object) -> bool:
        return anchor_id in self.anchors

    def spec(self, anchor_id: str) -> AnchorSpec:
        try:
            return self.anchors[anchor_id]
        except KeyError:
            raise Escalation("UNKNOWN_ANCHOR", anchor_id) from None

    def describe(self) -> list[dict[str, Any]]:
        """Zero-PHI description sent to the synthesizer."""
        out = []
        for spec in self.anchors.values():
            item: dict[str, Any] = {"anchor": spec.anchor_id, "kind": spec.kind}
            if spec.description:
                item["description"] = spec.description
            if spec.columns:
                item["columns"] = dict(spec.columns)
            out.append(item)
        return out

    def to_json(self) -> dict[str, Any]:
        return {
            "portal_origin": self.portal_origin,
            "modal_selector": self.modal_selector,
            "modal_text_selector": self.modal_text_selector,
            "modal_option_selector": self.modal_option_selector,
            "home_anchor": self.home_anchor,
            "close_anchors": list(self.close_anchors),
            "error_selector": self.error_selector,
            "anchors": [
                {
                    "anchor_id": s.anchor_id,
                    "selector": s.selector,
                    "kind": s.kind,
                    "description": s.description,
                    "columns": dict(s.columns),
                    "value_type": s.value_type,
                    "commits": s.commits,
                    # Only when declared, so existing catalogs keep their JSON.
                    **(
                        {"identity_labels": list(s.identity_labels)}
                        if s.identity_labels
                        else {}
                    ),
                }
                for s in self.anchors.values()
            ],
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> AnchorCatalog:
        anchors = {
            a["anchor_id"]: AnchorSpec(
                anchor_id=a["anchor_id"],
                selector=a["selector"],
                kind=a.get("kind", "control"),
                description=a.get("description", ""),
                columns=dict(a.get("columns", {})),
                value_type=a.get("value_type", "label"),
                commits=bool(a.get("commits", False)),
                identity_labels=_label_tuple(a.get("identity_labels", ())),
            )
            for a in data["anchors"]
        }
        return cls(
            portal_origin=data["portal_origin"],
            anchors=anchors,
            modal_selector=data["modal_selector"],
            modal_text_selector=data["modal_text_selector"],
            modal_option_selector=data["modal_option_selector"],
            home_anchor=data["home_anchor"],
            close_anchors=tuple(data.get("close_anchors", ())),
            error_selector=data.get("error_selector", DEFAULT_ERROR_SELECTOR),
        )

    def restricted_to(self, used: Iterable[str]) -> AnchorCatalog:
        """The catalog a program is checked against: anchors seen in demos.

        Only demonstrated anchors stay. The home and close anchors are kept as
        names for recovery, which runs against the full catalog, but a program
        may not call them unless a demonstration did.
        """
        keep = set(used)
        return AnchorCatalog(
            portal_origin=self.portal_origin,
            anchors={k: v for k, v in self.anchors.items() if k in keep},
            modal_selector=self.modal_selector,
            modal_text_selector=self.modal_text_selector,
            modal_option_selector=self.modal_option_selector,
            home_anchor=self.home_anchor,
            close_anchors=self.close_anchors,
            error_selector=self.error_selector,
        )

    @property
    def has_commits(self) -> bool:
        return any(s.commits for s in self.anchors.values())


@dataclass
class DemoTrace:
    """One recorded demonstration: the input row, the kernel calls, the output."""

    record: dict[str, Any]
    events: list[dict[str, Any]]
    output: dict[str, Any]

    def anchors_used(self) -> set[str]:
        used: set[str] = set()
        for ev in self.events:
            if ev.get("anchor"):
                used.add(ev["anchor"])
            for key, val in (ev.get("args") or {}).items():
                if key in _KERNEL_ANCHOR_ARGS and isinstance(val, str):
                    used.add(val)
                if key == "fields" and isinstance(val, Mapping):
                    used.update(v for v in val.values() if isinstance(v, str))
        return used

    def to_json(self) -> dict[str, Any]:
        return {"record": self.record, "events": self.events, "output": self.output}


#: Kernel arguments that name fields of a collector's ``fields`` (a list
#: of names): kept and aliased as those keys are, so each still names its
#: field.
_FIELD_NAME_LISTS = ("status_fields",)

#: The anchor parameters of the kernels' collectors (``collect_paginated``,
#: ``collect_list_and_detail``): each names a catalog anchor. Only these:
#: an argument "R123_anchor" ends like one but is screen text, the record
#: ID in it shifted.
_KERNEL_ANCHOR_ARGS = frozenset(
    {
        "item_anchor",
        "next_anchor",
        "next_disabled_anchor",
        "copy_anchor",
        "body_anchor",
        "identity_anchor",
        "empty_anchor",
        "detail_identity_anchor",
        "detail_ready_anchor",
        "back_anchor",
    }
)

#: Keyword names of kernel calls (:data:`_KERNEL_ANCHOR_ARGS` among them);
#: any other argument name is screen text. Each is a parameter of the op,
#: never text on the screen: an identifier "st" shifted inside
#: "status_fields" would leave the collector's field list unaliased.
_KERNEL_ARG_NAMES = frozenset(
    {
        *_KERNEL_ANCHOR_ARGS,
        "fields",
        "identity",
        "skip_statuses",
        "status_field",
        "max_pages",
        *_FIELD_NAME_LISTS,
    }
)


def _kernel_arg_name(key: Any) -> bool:
    """Whether ``key`` names a parameter of a kernel call
    (:data:`_KERNEL_ARG_NAMES`)."""
    return isinstance(key, str) and key in _KERNEL_ARG_NAMES


#: Output field types the runner and shifter understand.
OUTPUT_ITEM_TYPES = ("label", "identifier", "date", "free_text")


def shift_trace(
    trace: DemoTrace,
    shifter: FormatPreservingPhiShifter,
    *,
    input_schema: Mapping[str, str],
    output_schema: Mapping[str, Any],
    catalog: AnchorCatalog,
) -> dict[str, Any]:
    """Return a zero-PHI copy of ``trace`` with every value replaced or shifted."""

    def walk_output(value: Any, schema: Any, fn: Callable[[Any, str], Any]) -> Any:
        if isinstance(schema, list):
            return [walk_output(v, schema[0], fn) for v in (value or [])]
        if isinstance(schema, Mapping):
            return {
                k: walk_output((value or {}).get(k), t, fn) for k, t in schema.items()
            }
        return fn(value, schema)

    def table_rows(rows: Any, spec: AnchorSpec, fn: Callable[[Any, str], Any]) -> Any:
        # Declared column headers are catalog layout; any other header is
        # screen text like the cells under it.
        return [
            {
                (col if col in spec.columns else fn(col, "text")): fn(
                    val, spec.columns.get(col, "text")
                )
                for col, val in row.items()
            }
            for row in rows or []
        ]

    def any_value(value: Any, fn: Callable[[Any, str], Any]) -> Any:
        # A result no op handler knows: every key, string and number in it
        # is treated as screen text, at any depth.
        if isinstance(value, Mapping):
            return {fn(k, "text"): any_value(v, fn) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [any_value(v, fn) for v in value]
        if value is None or isinstance(value, bool):
            return value
        return fn(value, "text")

    def anchor_arg(value: Any, fn: Callable[[Any, str], Any]) -> Any:
        # A catalog anchor id is layout; anything else in its place, at any
        # depth, is screen text.
        if isinstance(value, str) and value in catalog:
            return value
        return any_value(value, fn)

    def kernel_args(args: Any, fn: Callable[[Any, str], Any]) -> Any:
        if not isinstance(args, Mapping):
            return any_value(args, fn)
        out: dict[Any, Any] = {}
        for k, v in args.items():
            key = k if _kernel_arg_name(k) else fn(k, "text")
            if k == "identity" and isinstance(v, Mapping):
                out[key] = {fn(f, "arg_name"): fn(x, "text") for f, x in v.items()}
            elif k == "fields" and isinstance(v, Mapping):
                out[key] = {fn(f, "arg_name"): anchor_arg(a, fn) for f, a in v.items()}
            elif k in _FIELD_NAME_LISTS and isinstance(v, (list, tuple)):
                out[key] = [fn(f, "arg_name") for f in v]
            elif k in _KERNEL_ANCHOR_ARGS:
                out[key] = anchor_arg(v, fn)
            else:
                out[key] = any_value(v, fn)
        return out

    def paged_items(ev: Mapping[str, Any], fn: Callable[[Any, str], Any]) -> Any:
        fields = (ev.get("args") or {}).get("fields") or {}
        if not isinstance(fields, Mapping):
            fields = {}
        out = []
        for item in ev.get("result") or []:
            shifted = {}
            for key, val in item.items():
                if key == "text":
                    kind = "free_text"
                elif (
                    key in fields
                    and isinstance(fields[key], str)
                    and fields[key] in catalog
                ):
                    kind = catalog.spec(fields[key]).value_type
                else:
                    kind = "text"
                shifted[fn(key, "arg_name")] = fn(val, kind)
            out.append(shifted)
        return out

    def visit(fn: Callable[[Any, str], Any]) -> dict[str, Any]:
        record = {k: fn(v, input_schema[k]) for k, v in trace.record.items()}
        events = []
        for ev in trace.events:
            out = {}
            for k, v in ev.items():
                if (k == "anchor" and isinstance(v, str) and v in catalog) or (
                    k == "op" and v in CTX_METHODS
                ):
                    out[k] = v
                elif k == "index" and isinstance(v, int) and 0 <= v < MAX_LOOP_BOUND:
                    out[k] = fn(v, "row_index")
                elif k not in ("value", "result", "args"):
                    out[fn(k, "text")] = any_value(v, fn)
            op = ev.get("op")
            if "value" in ev:
                out["value"] = any_value(ev["value"], fn)
            if "args" in ev:
                out["args"] = kernel_args(ev["args"], fn)
            if "result" in ev:
                if op == "read_table":
                    out["result"] = table_rows(
                        ev["result"], catalog.spec(ev["anchor"]), fn
                    )
                elif op in ("collect_paginated", "collect_list_and_detail"):
                    out["result"] = paged_items(ev, fn)
                elif op == "read_text":
                    out["result"] = fn(
                        ev["result"], catalog.spec(ev["anchor"]).value_type
                    )
                else:
                    out["result"] = any_value(ev["result"], fn)
            events.append(out)
        output = walk_output(trace.output, output_schema, fn)
        return {"record": record, "events": events, "output": output}

    def nested(value: Any, kind: str) -> bool:
        # A container where a scalar belongs: walked, never passed through.
        if kind == "name" and isinstance(value, Mapping):
            return False
        if kind == "date_list" and isinstance(value, (list, tuple)):
            return False
        return isinstance(value, (Mapping, list, tuple))

    def register(value: Any, kind: str) -> Any:
        if nested(value, kind):
            if isinstance(value, Mapping):
                for k, v in value.items():
                    register(k, "text")
                    register(v, kind)
            else:
                for v in value:
                    register(v, kind)
        elif kind in ("name", "identifier"):
            shifter.register(value, kind)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            # A bare number of three or more digits may be an identifier
            # that also appears inside text elsewhere in the trace.
            if kind != "row_index" and len(re.sub(r"\D", "", str(value))) >= 3:
                for text in _number_texts(value):
                    shifter.register(text, "identifier")
        return value

    visit(register)

    def shift(value: Any, kind: str) -> Any:
        if kind == "row_index":
            shifter.note_structural_number(value)
            return value
        if kind == "arg_name":
            # A name the program author chose (``fields`` and ``identity``
            # keys, item keys): kept whole here and aliased whole on the
            # wire, like schema keys (see :func:`_alias_trace`).
            return value if isinstance(value, str) else shift(value, "text")
        if nested(value, kind):
            if isinstance(value, Mapping):
                return {shift(k, "text"): shift(v, kind) for k, v in value.items()}
            return [shift(v, kind) for v in value]
        if value is None or isinstance(value, bool):
            return value
        if kind == "text":
            if isinstance(value, (int, float)):
                return shifter.shift_number(value)
            return shifter.vet_screen_text(str(value))
        return shifter.shift_value(value, kind)

    return visit(shift)


# ---------------------------------------------------------------------------
# AST security and anti-hardcoding firewall
# ---------------------------------------------------------------------------

#: Kernel calls a program may make. The first argument of an anchor call is
#: an anchor id from the catalog.
CTX_ANCHOR_METHODS = frozenset(
    {"fill", "click", "click_row", "read_text", "read_table", "is_visible"}
)
#: Combinators that take anchors as keyword arguments only.
CTX_COLLECT_METHODS = frozenset({"collect_paginated", "collect_list_and_detail"})
CTX_METHODS = CTX_ANCHOR_METHODS | CTX_COLLECT_METHODS | {"escalate", "date"}
CTX_ATTRIBUTES = frozenset({"today"})

#: Pure value methods a program may call.
PURE_METHODS = frozenset(
    {
        "split",
        "strip",
        "lower",
        "upper",
        "strftime",
        "shift_days",
        "startswith",
        "endswith",
        "get",
        "append",
        "items",
        "keys",
        "values",
        "join",
        "replace",
    }
)

#: Plain attributes a program may read (besides input schema fields).
VALUE_ATTRIBUTES = frozenset({"last", "first", "value"})

SAFE_BUILTINS: dict[str, Any] = {
    "len": len,
    "range": range,
    "min": min,
    "max": max,
    "sorted": sorted,
    "enumerate": enumerate,
    "zip": zip,
    "any": any,
    "all": all,
    "sum": sum,
    "abs": abs,
    "list": list,
    "dict": dict,
    "str": str,
    "int": int,
    "bool": bool,
    "tuple": tuple,
    "reversed": reversed,
    "isinstance": isinstance,
}
_ALLOWED_NAMES = frozenset(SAFE_BUILTINS) | {"loop_guard", "True", "False", "None"}

_FORBIDDEN_NODES: tuple[type[ast.AST], ...] = (
    ast.Import,
    ast.ImportFrom,
    ast.Global,
    ast.Nonlocal,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    ast.Raise,
    ast.Delete,
    ast.Lambda,
    ast.ClassDef,
    ast.AsyncFunctionDef,
    ast.AsyncFor,
    ast.Await,
    ast.Yield,
    ast.YieldFrom,
    ast.JoinedStr,
    ast.NamedExpr,
    ast.Starred,
    ast.Assert,
    ast.GeneratorExp,
)
# ``match`` reads attributes implicitly (``case C(attr=x)``), which the
# attribute checks below never see.
for _name in ("TryStar", "Match"):
    if hasattr(ast, _name):
        _FORBIDDEN_NODES = (*_FORBIDDEN_NODES, getattr(ast, _name))

#: Most iterations a constant loop bound may ask for, and most items any one
#: loop or comprehension may take at run time.
MAX_LOOP_BOUND = 1000
#: Most loop and comprehension steps one call of a program may take in total.
MAX_RUNTIME_STEPS = 10_000
#: Most entries a program may pass as ``skip_statuses`` or ``status_fields``,
#: and the longest each entry may be. Every status comparison a collector
#: makes is one step of the record's :data:`MAX_RUNTIME_STEPS`: with 2 fields
#: and 2 statuses a record can check 2500 items, with 8 and 8 about 150.
MAX_STATUS_ENTRIES = 8
MAX_STATUS_LEN = 100


@dataclass(frozen=True)
class FirewallResult:
    ok: bool
    violations: tuple[str, ...]


def _number_texts(value: int | float) -> set[str]:
    """How a number may appear as text: ``731942.0`` is also ``731942``."""
    out = {str(value)}
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        out.add(str(int(value)))
    return out


def _date_shaped(text: str) -> bool:
    return DATE_RE.search(text) is not None or OTHER_DATE_RE.search(text) is not None


def _folded_str(node: ast.AST) -> str | None:
    """The value of a string literal or a ``+`` of string literals, else None."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _folded_str(node.left), _folded_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


class TaintSet:
    """Demonstration values a program may not hardcode, kept as salted digests.

    A value matches after ``strip().casefold()``; values shorter than three
    characters are ignored. Only digests are stored, so the set can be saved
    next to a program without writing names or note text to disk.
    """

    def __init__(self, digests: Iterable[str], salt: bytes) -> None:
        self.salt = salt
        self.digests = frozenset(digests)

    @staticmethod
    def _norm(text: str) -> str | None:
        norm = str(text).strip().casefold()
        return norm if len(norm) >= 3 else None

    def _digest(self, norm: str) -> str:
        return hashlib.sha256(self.salt + norm.encode("utf-8")).hexdigest()

    @classmethod
    def from_literals(
        cls, literals: Iterable[str], salt: bytes | None = None
    ) -> TaintSet:
        out = cls((), salt if salt is not None else os.urandom(16))
        norms = {n for n in map(cls._norm, literals) if n is not None}
        out.digests = frozenset(out._digest(n) for n in norms)
        return out

    def __contains__(self, text: object) -> bool:
        norm = self._norm(str(text))
        return norm is not None and self._digest(norm) in self.digests

    def __len__(self) -> int:
        return len(self.digests)

    def to_json(self) -> dict[str, Any]:
        return {"salt": self.salt.hex(), "sha256": sorted(self.digests)}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> TaintSet:
        return cls(data["sha256"], bytes.fromhex(data["salt"]))


def verify_record_program_ast(
    code: str,
    *,
    catalog: AnchorCatalog,
    input_fields: Iterable[str],
    tainted_literals: Iterable[str] | TaintSet = (),
) -> FirewallResult:
    """Check a synthesized ``process_record(record, ctx)`` before it may run.

    The program must be one function over the kernel in ``ctx`` and a few pure
    value methods. It may not import, raise, open files, touch dunders or any
    ``_``-prefixed name, build strings with ``.format()`` or f-strings, loop
    with ``while`` (``for i in loop_guard(max_iters=N)`` is the bounded
    form), name an anchor that is not in ``catalog``, or contain a value seen
    in a demonstration (``tainted_literals``) or any date literal, also when
    split into literals joined with ``+``. It may not use ``match`` or bind a
    builtin's name. Violation strings never echo a literal value.
    """
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        return FirewallResult(False, (f"syntax_error:line_{exc.lineno}",))

    violations: list[str] = []
    fields = frozenset(input_fields)
    tainted = (
        tainted_literals
        if isinstance(tainted_literals, TaintSet)
        else TaintSet.from_literals(tainted_literals)
    )

    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    if len(tree.body) != 1 or len(funcs) != 1:
        violations.append("module_must_contain_only_process_record")
    else:
        fn = funcs[0]
        arg_names = [a.arg for a in fn.args.args]
        if fn.name != "process_record" or arg_names != ["record", "ctx"]:
            violations.append("signature_must_be_process_record(record, ctx)")
        if (
            fn.decorator_list
            or fn.args.defaults
            or fn.args.kwonlyargs
            or fn.args.vararg
            or fn.args.kwarg
            or fn.args.posonlyargs
            or fn.returns is not None
        ):
            violations.append("process_record_must_be_plain")

    call_funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    local_names: set[str] = {"record", "ctx"}
    for node in ast.walk(tree):
        bound = None
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound = node.id
        elif isinstance(node, ast.arg):
            bound = node.arg
        if bound is None:
            continue
        if bound in _ALLOWED_NAMES:
            violations.append("builtin_rebinding")
        else:
            local_names.add(bound)

    def literal_ok(text: str) -> None:
        if _date_shaped(text):
            violations.append("hardcoded_date_literal")
        elif text in tainted:
            violations.append("tainted_demo_literal")

    def iter_ok(it: ast.AST) -> None:
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Name):
            if it.func.id == "loop_guard":
                bound = [k.value for k in it.keywords if k.arg == "max_iters"]
                if (
                    it.args
                    or len(bound) != 1
                    or not isinstance(bound[0], ast.Constant)
                    or not isinstance(bound[0].value, int)
                    or not 1 <= bound[0].value <= MAX_LOOP_BOUND
                ):
                    violations.append("loop_guard_needs_constant_max_iters")
            elif it.func.id == "range":
                for a in it.args:
                    if (
                        isinstance(a, ast.Constant)
                        and isinstance(a.value, int)
                        and a.value > MAX_LOOP_BOUND
                    ):
                        violations.append("range_bound_too_large")

    def anchor_ok(arg: ast.AST, where: str) -> None:
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            violations.append(f"dynamic_anchor_id:{where}")
        elif arg.value not in catalog:
            violations.append(f"unknown_anchor_id:{where}")

    for node in ast.walk(tree):
        if isinstance(node, ast.While):
            violations.append("unbounded_while:use_for_i_in_loop_guard(max_iters=N)")
            continue
        if isinstance(node, _FORBIDDEN_NODES):
            violations.append(f"forbidden_syntax:{type(node).__name__}")
            continue
        if isinstance(node, ast.FunctionDef) and node is not (
            funcs[0] if funcs else None
        ):
            violations.append("nested_function")
        if isinstance(node, ast.Name):
            if node.id.startswith("_"):
                violations.append("underscore_identifier")
            elif node.id not in local_names and node.id not in _ALLOWED_NAMES:
                violations.append(f"unknown_name:{node.id}")
        elif isinstance(node, ast.arg) and node.arg.startswith("_"):
            violations.append("underscore_identifier")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                violations.append("underscore_attribute")
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                # ``ctx.today = ...`` or ``record.x += 1`` would change the
                # runtime objects the program is handed.
                violations.append("attribute_store")
        elif isinstance(node, ast.keyword) and node.arg is None:
            violations.append("forbidden_syntax:double_star_kwargs")
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, bytes):
                violations.append("bytes_literal")
            elif isinstance(node.value, str):
                literal_ok(node.value)
            elif isinstance(node.value, (int, float)) and not isinstance(
                node.value, bool
            ):
                if any(text in tainted for text in _number_texts(node.value)):
                    violations.append("tainted_demo_literal")
        elif (
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, (ast.USub, ast.UAdd))
            and isinstance(node.operand, ast.Constant)
            and isinstance(node.operand.value, (int, float))
            and not isinstance(node.operand.value, bool)
        ):
            # ``-731942.0`` is one signed number; its inner constant is
            # checked on its own as well.
            signed = node.operand.value
            if isinstance(node.op, ast.USub):
                signed = -signed
            if any(text in tainted for text in _number_texts(signed)):
                violations.append("tainted_demo_literal")
        elif isinstance(node, ast.BinOp):
            folded = _folded_str(node)
            if folded is not None:
                literal_ok(folded)
        elif isinstance(node, ast.AugAssign):
            # Only ``name op= value`` is routed through the bounded operators;
            # ``d[k] op= x`` is refused for every operator.
            if not isinstance(node.target, ast.Name):
                violations.append("augmented_assign_needs_a_name")
        elif isinstance(node, (ast.For, ast.comprehension)):
            iter_ok(node.iter)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                recv = func.value
                if func.attr == "format":
                    violations.append("forbidden_call:format")
                elif isinstance(recv, ast.Name) and recv.id == "ctx":
                    if func.attr not in CTX_METHODS:
                        violations.append(f"unknown_ctx_method:{func.attr}")
                    elif func.attr in CTX_ANCHOR_METHODS:
                        if node.args:
                            anchor_ok(node.args[0], func.attr)
                        else:
                            violations.append(f"missing_anchor_id:{func.attr}")
                    elif func.attr in CTX_COLLECT_METHODS:
                        for kw in node.keywords:
                            if kw.arg and kw.arg.endswith("_anchor"):
                                if isinstance(kw.value, ast.Constant) and (
                                    kw.value.value is None
                                ):
                                    continue
                                anchor_ok(kw.value, kw.arg)
                            elif kw.arg == "fields":
                                if not isinstance(kw.value, ast.Dict):
                                    violations.append("fields_must_be_dict_literal")
                                else:
                                    for v in kw.value.values:
                                        anchor_ok(v, "fields")
                            elif kw.arg in ("skip_statuses", "status_fields"):
                                violations.extend(_status_list_violations(kw))
                        if node.args:
                            violations.append(f"{func.attr}_takes_keywords_only")
                elif func.attr not in PURE_METHODS:
                    violations.append(f"forbidden_method:{func.attr}")
                elif func.attr in ("join", "replace") and node.keywords:
                    # ``replace(count=...)`` would skip the metered call.
                    violations.append(f"forbidden_call:{func.attr}_keywords")
            elif isinstance(func, ast.Name):
                if func.id not in _ALLOWED_NAMES:
                    violations.append(f"forbidden_call:{func.id}")
            else:
                violations.append("forbidden_call:indirect")
        if (
            isinstance(node, ast.Attribute)
            and not node.attr.startswith("_")
            and id(node) not in call_funcs
        ):
            recv = node.value
            if isinstance(recv, ast.Name) and recv.id == "ctx":
                if node.attr not in CTX_ATTRIBUTES:
                    violations.append(f"unknown_ctx_attribute:{node.attr}")
            elif isinstance(recv, ast.Name) and recv.id == "record":
                if node.attr not in fields:
                    violations.append(f"unknown_record_field:{node.attr}")
            elif node.attr not in VALUE_ATTRIBUTES and node.attr not in fields:
                violations.append(f"forbidden_attribute:{node.attr}")

    return FirewallResult(not violations, tuple(dict.fromkeys(violations)))


def _status_list_violations(kw: ast.keyword) -> list[str]:
    """Firewall check of a ``skip_statuses`` or ``status_fields`` argument:
    a list or tuple literal of at most :data:`MAX_STATUS_ENTRIES` strings,
    each at most :data:`MAX_STATUS_LEN` long."""
    value = kw.value
    if not isinstance(value, (ast.List, ast.Tuple)) or not all(
        isinstance(e, ast.Constant) and isinstance(e.value, str) for e in value.elts
    ):
        return [f"{kw.arg}_must_be_string_list_literal"]
    if len(value.elts) > MAX_STATUS_ENTRIES or any(
        len(e.value) > MAX_STATUS_LEN for e in value.elts
    ):
        return [f"{kw.arg}_too_long"]
    return []


def _status_list(value: Any, name: str) -> tuple[str, ...]:
    """Run-time check of the same argument; programs reach the collectors
    through the kernel, and other callers skip the firewall."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise Escalation("BAD_ARGUMENT", f"{name} must be a list of strings")
    if len(value) > MAX_STATUS_ENTRIES:
        raise Escalation("WORK_BUDGET_EXCEEDED", f"{name}>{MAX_STATUS_ENTRIES}")
    for entry in value:
        if not isinstance(entry, str):
            raise Escalation("BAD_ARGUMENT", f"{name} must be a list of strings")
        if len(entry) > MAX_STATUS_LEN:
            raise Escalation("WORK_BUDGET_EXCEEDED", f"{name}_entry>{MAX_STATUS_LEN}")
    return tuple(value)


class _WorkBudget:
    """Counts loop and comprehension steps during one call of a program."""

    def __init__(self, max_steps: int = MAX_RUNTIME_STEPS) -> None:
        self.max_steps = max_steps
        self.steps = 0

    def charge(self, steps: int = 1) -> None:
        """Count ``steps`` units of work done for the program by the runtime."""
        self.steps += steps
        if self.steps > self.max_steps:
            raise Escalation("WORK_BUDGET_EXCEEDED", f"steps>{self.max_steps}")

    def iterate(self, iterable: Iterable[Any]) -> Iterator[Any]:
        taken = 0
        for item in iterable:
            taken += 1
            self.steps += 1
            if taken > MAX_LOOP_BOUND:
                raise Escalation("WORK_BUDGET_EXCEEDED", f"loop_items>{MAX_LOOP_BOUND}")
            if self.steps > self.max_steps:
                raise Escalation("WORK_BUDGET_EXCEEDED", f"steps>{self.max_steps}")
            yield item


#: Budget of the program call now running, so runtime combinators the program
#: calls through ``ctx`` charge their work to the same record.
_ACTIVE_BUDGET: contextvars.ContextVar[_WorkBudget | None] = contextvars.ContextVar(
    "openadapt_demo_synthesis_budget", default=None
)


def _charge_work(steps: int = 1) -> None:
    """Charge ``steps`` to the running program's budget (none outside one)."""
    budget = _ACTIVE_BUDGET.get()
    if budget is not None:
        budget.charge(steps)


def _bounded_range(*args: int) -> range:
    out = range(*args)
    if len(out) > MAX_LOOP_BOUND:
        raise Escalation("WORK_BUDGET_EXCEEDED", f"range>{MAX_LOOP_BOUND}")
    return out


#: Longest string, list or tuple ``*`` may build.
MAX_SEQUENCE_REPEAT = 1000
#: Longest string, list or tuple any one operation may build.
MAX_SEQUENCE_LEN = 1_000_000
#: Largest exponent ``**`` and ``<<`` may use.
MAX_EXPONENT = 64
#: Largest integer, in bits, any ``*``, ``+``, ``**`` or ``<<`` may produce.
MAX_INT_BITS = 4096

_SEQUENCES = (str, list, tuple)


def _sized(value: Any, cap: int = MAX_SEQUENCE_LEN) -> Any:
    if isinstance(value, _SEQUENCES) and len(value) > cap:
        raise Escalation("WORK_BUDGET_EXCEEDED", f"sequence>{cap}")
    return value


def _metered_builtins(budget: _WorkBudget) -> dict[str, Any]:
    """Builtins that consume a whole iterable, each counted by ``budget``."""
    it = budget.iterate

    def one_or_many(fn: Callable[..., Any]) -> Callable[..., Any]:
        # min(a, b) compares values; min(xs) walks xs.
        def call(*args: Any, **kwargs: Any) -> Any:
            if len(args) == 1:
                return fn(it(args[0]), **kwargs)
            return fn(*args, **kwargs)

        return call

    def single(fn: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            if args:
                return fn(it(args[0]), *args[1:], **kwargs)
            return fn(**kwargs)

        return call

    def metered_dict(*args: Any, **kwargs: Any) -> dict[Any, Any]:
        if args:
            src = args[0]
            pairs = src.items() if isinstance(src, Mapping) else src
            return dict(it(pairs), **kwargs)
        return dict(**kwargs)

    return {
        "list": single(list),
        "tuple": single(tuple),
        "sorted": single(sorted),
        "sum": single(sum),
        "any": single(any),
        "all": single(all),
        "enumerate": single(enumerate),
        "min": one_or_many(min),
        "max": one_or_many(max),
        "zip": lambda *args: zip(*(it(a) for a in args)),
        "reversed": lambda seq: reversed(list(it(seq))),
        "dict": metered_dict,
    }


def _oa_binop(op: str, left: Any, right: Any) -> Any:
    """``*``, ``+``, ``**`` and ``<<`` with bounded results."""
    out = _oa_binop_raw(op, left, right)
    if isinstance(out, int) and out.bit_length() > MAX_INT_BITS:
        raise Escalation("WORK_BUDGET_EXCEEDED", f"int>{MAX_INT_BITS}_bits")
    return out


def _oa_binop_raw(op: str, left: Any, right: Any) -> Any:
    if op == "mul":
        for seq, n in ((left, right), (right, left)):
            if isinstance(seq, _SEQUENCES) and isinstance(n, int):
                if len(seq) * max(n, 0) > MAX_SEQUENCE_REPEAT:
                    raise Escalation(
                        "WORK_BUDGET_EXCEEDED", f"repeat>{MAX_SEQUENCE_REPEAT}"
                    )
        return left * right
    if op == "add":
        if isinstance(left, _SEQUENCES) and isinstance(right, _SEQUENCES):
            if len(left) + len(right) > MAX_SEQUENCE_LEN:
                raise Escalation("WORK_BUDGET_EXCEEDED", f"sequence>{MAX_SEQUENCE_LEN}")
        return left + right
    if isinstance(right, (int, float)) and abs(right) > MAX_EXPONENT:
        raise Escalation("WORK_BUDGET_EXCEEDED", f"exponent>{MAX_EXPONENT}")
    return left**right if op == "pow" else left << right


def _bounded_join(sep: Any, items: Iterable[Any], budget: _WorkBudget) -> Any:
    """``sep.join(items)``, refused before building a result over the cap."""
    if not isinstance(sep, str):
        return _sized(sep.join(budget.iterate(items)))
    pieces = list(budget.iterate(items))
    total = len(sep) * max(len(pieces) - 1, 0)
    for piece in pieces:
        if isinstance(piece, str):
            total += len(piece)
        if total > MAX_SEQUENCE_LEN:
            raise Escalation("WORK_BUDGET_EXCEEDED", f"sequence>{MAX_SEQUENCE_LEN}")
    return sep.join(pieces)


def _bounded_replace(s: Any, *args: Any) -> Any:
    """``s.replace(old, new[, count])``, refused before building an oversize result."""
    if not (
        isinstance(s, str)
        and 2 <= len(args) <= 3
        and isinstance(args[0], str)
        and isinstance(args[1], str)
    ):
        return _sized(s.replace(*args))
    old, new = args[0], args[1]
    hits = len(s) + 1 if old == "" else s.count(old)
    if len(args) == 3 and isinstance(args[2], int) and args[2] >= 0:
        hits = min(hits, args[2])
    if len(s) + hits * max(0, len(new) - len(old)) > MAX_SEQUENCE_LEN:
        raise Escalation("WORK_BUDGET_EXCEEDED", f"sequence>{MAX_SEQUENCE_LEN}")
    return s.replace(*args)


def _metered_method(budget: _WorkBudget) -> Callable[..., Any]:
    """``.join`` walks its argument through ``budget``; results are bounded
    before they are built."""

    def call(recv: Any, name: str, *args: Any) -> Any:
        if name == "join" and len(args) == 1:
            return _bounded_join(recv, args[0], budget)
        if name == "replace":
            return _bounded_replace(recv, *args)
        return _sized(getattr(recv, name)(*args))

    return call


_BINOPS = {ast.Mult: "mul", ast.Add: "add", ast.Pow: "pow", ast.LShift: "lshift"}


class _MeterLoops(ast.NodeTransformer):
    """Route loops, sequence-building operators and ``join`` through the budget."""

    def _meter(self, it: ast.expr) -> ast.expr:
        return ast.Call(
            func=ast.Name(id="__oa_iter__", ctx=ast.Load()), args=[it], keywords=[]
        )

    def visit_For(self, node: ast.For) -> ast.AST:
        self.generic_visit(node)
        node.iter = self._meter(node.iter)
        return node

    def visit_comprehension(self, node: ast.comprehension) -> ast.AST:
        self.generic_visit(node)
        node.iter = self._meter(node.iter)
        return node

    def _binop(self, op: ast.operator, left: ast.expr, right: ast.expr) -> ast.expr:
        return ast.Call(
            func=ast.Name(id="__oa_binop__", ctx=ast.Load()),
            args=[ast.Constant(_BINOPS[type(op)]), left, right],
            keywords=[],
        )

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        if type(node.op) in _BINOPS:
            return self._binop(node.op, node.left, node.right)
        return node

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        self.generic_visit(node)
        if type(node.op) in _BINOPS and isinstance(node.target, ast.Name):
            load = ast.Name(id=node.target.id, ctx=ast.Load())
            return ast.Assign(
                targets=[node.target], value=self._binop(node.op, load, node.value)
            )
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in ("join", "replace")
            and not node.keywords
            and not (isinstance(func.value, ast.Name) and func.value.id == "ctx")
        ):
            return ast.Call(
                func=ast.Name(id="__oa_method__", ctx=ast.Load()),
                args=[func.value, ast.Constant(func.attr), *node.args],
                keywords=[],
            )
        return node


def compile_record_program(
    code: str,
    *,
    catalog: AnchorCatalog,
    input_fields: Iterable[str],
    tainted_literals: Iterable[str] | TaintSet = (),
) -> Callable[[RecordView, Any], dict[str, Any]]:
    """Firewall-check ``code`` and return its ``process_record``.

    Each call may take at most :data:`MAX_LOOP_BOUND` items from any one loop
    or comprehension and :data:`MAX_RUNTIME_STEPS` steps in total; more
    escalates ``WORK_BUDGET_EXCEEDED``.
    """
    result = verify_record_program_ast(
        code,
        catalog=catalog,
        input_fields=input_fields,
        tainted_literals=tainted_literals,
    )
    if not result.ok:
        raise Escalation("PROGRAM_REJECTED", ",".join(result.violations))
    budget = _WorkBudget()
    tree = ast.fix_missing_locations(_MeterLoops().visit(ast.parse(code)))
    namespace: dict[str, Any] = {
        "__builtins__": {
            **SAFE_BUILTINS,
            **_metered_builtins(budget),
            "range": _bounded_range,
        },
        "loop_guard": loop_guard,
        "__oa_iter__": budget.iterate,
        "__oa_binop__": _oa_binop,
        "__oa_method__": _metered_method(budget),
    }
    exec(compile(tree, "<process_record>", "exec"), namespace)  # noqa: S102
    fn = namespace["process_record"]

    def process_record(record: RecordView, ctx: Any) -> dict[str, Any]:
        budget.steps = 0
        token = _ACTIVE_BUDGET.set(budget)
        try:
            return fn(record, ctx)
        finally:
            _ACTIVE_BUDGET.reset(token)

    return process_record


# ---------------------------------------------------------------------------
# Runtime combinator 1: step_with_interrupts
# ---------------------------------------------------------------------------


@dataclass
class ModalSnapshot:
    """A dialog on screen: its words with positions, and its option labels."""

    words: list[Any]
    options: list[str]
    screenshot_png: bytes = b""
    #: Origin the dialog's branch must belong to. Empty means the runner's.
    origin: str = ""

    def text(self) -> str:
        return " ".join(str(getattr(w, "text", w)) for w in self.words)


class _ModalNode(NamedTuple):
    """One dialog node that shows, as :data:`_MODAL_READ_JS` reads it."""

    text: str
    x: int
    y: int
    width: int
    height: int
    #: An option (or in one), not prompt or title text.
    option: bool
    #: Each text of it that shows, ``(text, x, y)`` where it is drawn,
    #: from the dialog's top left corner.
    pieces: tuple[tuple[str, int, int], ...]
    #: Its box's top left corner, from the dialog's: a scroll of the page
    #: that brings an option into view moves it not at all.
    place: tuple[int, int] = (0, 0)


def _reading_order(nodes: Sequence[_ModalNode]) -> list[_ModalNode]:
    """``nodes`` as read: line by line down the screen (a node is on a
    line when its middle is within half a line's height of the line's
    first), each line across."""
    lines: list[list[_ModalNode]] = []
    for n in sorted(nodes, key=lambda n: n.y + n.height / 2):
        if lines:
            first = lines[-1][0]
            mid = first.y + first.height / 2
            if abs(n.y + n.height / 2 - mid) < max(first.height, n.height) / 2:
                lines[-1].append(n)
                continue
        lines.append([n])
    return [n for line in lines for n in sorted(line, key=lambda n: n.x)]


def _modal_layout(nodes: Sequence[_ModalNode]) -> list[Any]:
    """What an answer to a dialog is approved for: each node's text, place
    and part (option or prompt), and where each text of it is drawn, down
    the screen then across. Words that trade places (flex ``order``) or an
    option turned prompt text make another dialog, whatever OcrWord the
    installed openadapt-flow has. Places are taken in the dialog, not on
    the viewport: the press's own scroll to an option below the fold
    leaves the dialog as approved."""
    return [(n.text, n.place, n.option, n.pieces) for n in nodes]


def _ocr_word_type(cls: type) -> type:
    """``cls``, an OCR word class, able to take ``interactive``: itself
    when it has the field (openadapt-flow 4.3 on), else a subclass adding
    it (4.2.0's six-field ``OcrWord``), still an instance of ``cls`` for
    the branch matcher, so a dialog option's box is marked on either."""
    if not dataclasses.is_dataclass(cls) or any(
        f.name == "interactive" for f in dataclasses.fields(cls)
    ):
        return cls
    return _with_interactive(cls)


@functools.cache
def _with_interactive(cls: type) -> type:
    params = getattr(cls, "__dataclass_params__", None)
    return dataclasses.make_dataclass(
        cls.__name__,
        [("interactive", bool, field(default=False))],
        bases=(cls,),
        frozen=bool(getattr(params, "frozen", False)),
    )


def ocr_word(cls: type | None = None, **fields: Any) -> Any:
    """An OCR word of ``cls`` (openadapt-flow's ``OcrWord`` by default)
    with ``fields``, ``interactive`` among them whatever Flow is installed
    (:func:`_ocr_word_type`)."""
    if cls is None:
        from openadapt_flow.pixel_prepare_card import OcrWord

        cls = OcrWord
    return _ocr_word_type(cls)(**fields)


#: How far apart :func:`card_ocr_words` sets the words on each side of a
#: control box's edge: past any gap openadapt-flow 4.2.0 reads as one
#: label's (at most 1.5 lines' height, for a line of OCR words), wherever
#: on screen the words started.
_CONTROL_APART = 10_000


def card_ocr_words(words: Sequence[Any]) -> list[Any]:
    """``words`` as openadapt-flow's card builder must take them for each
    control box (``interactive``) to be its own option. Flow 4.3 on keeps
    such a box apart itself: the words go as they are. Flow 4.2.0, which
    the launcher locks, drops the mark and joins boxes closer than its gap
    rule (two buttons 10 px apart read "Continue Dismiss"), on rows it
    groups by a running middle, so staggered controls a line apart may share
    one. There, in reading order, every word is moved right by
    :data:`_CONTROL_APART` for each control edge before it: a control starts
    a band of its own and the word after it another, its line kept. Order
    on a line never changes, so a prompt read across inline controls ("Move
    from", Draft, "to", Final, "?") reads as shown, never with the controls
    first; and no control is near enough to join a neighbor, a control or a
    word, on whatever row Flow puts them (Flow takes x for that alone).
    Each line is centered on a band of its own, the lines as far apart, so
    Flow's running middle never moves a word to another line, and each word
    on it set right of the one before, so two read at one x keep their
    order."""
    from openadapt_flow.pixel_prepare_card import OcrWord

    if (
        not words
        or (
            dataclasses.is_dataclass(OcrWord)
            and any(f.name == "interactive" for f in dataclasses.fields(OcrWord))
        )
        # With no boxes at all, Flow sets each word apart as it is.
        or not any(w.x or w.y or w.width or w.height for w in words)
    ):
        return list(words)
    # Lines in reading order, as Flow groups its rows: a word joins the
    # first line whose running middle (the mean of its words' middles) is
    # within 0.6 of the shorter of its height and the line's mean height
    # (10 px at least), from the top word down.
    lines: list[list[Any]] = []
    marks: list[list[float]] = []
    for w in sorted(words, key=lambda w: (w.y, w.x)):
        h = float(w.height) if w.height > 0 else 16.0
        mid = float(w.y) + h / 2
        for line, mark in zip(lines, marks):
            if abs(mid - mark[0]) <= max(10.0, 0.6 * min(h, mark[1])):
                line.append(w)
                n = len(line)
                mark[0] = (mark[0] * (n - 1) + mid) / n
                mark[1] = (mark[1] * (n - 1) + h) / n
                break
        else:
            lines.append([w])
            marks.append([mid, h])
    ordered = [w for line in lines for w in sorted(line, key=lambda w: w.x)]
    # Each line's words centered on a band of their own, heights kept
    # (Flow measures its gaps by them): however Flow takes their middles,
    # no word of one line falls on another, so "Archive" (16 px down, 28
    # tall), Draft (36 tall) and "now?" (12 px down, 16 tall) read on one
    # line in the order shown.
    line_of = {id(w): i for i, line in enumerate(lines) for w in line}
    edges = [
        i > 0
        and (
            getattr(w, "interactive", False)
            or getattr(ordered[i - 1], "interactive", False)
        )
        for i, w in enumerate(ordered)
    ]
    moved: dict[int, Any] = {}
    band = 0
    shift = 0
    for i, w in enumerate(ordered):
        band += edges[i]
        same_line = i > 0 and line_of[id(ordered[i - 1])] == line_of[id(w)]
        if not same_line:
            shift = 0
        # Flow 4.2.0 never parts a word from one of no width before it: a
        # word on an edge's near side is given one.
        width = max(w.width, 1) if i + 1 < len(ordered) and edges[i + 1] else w.width
        h = w.height if w.height > 0 else 16
        x = w.x + band * _CONTROL_APART + shift
        # Each word of a line right of the one before it: 4.2.0 takes a
        # row's words by x, ties as it found them (by y), so "now?" set at
        # the x of "Sync" before it, and centered higher for being taller,
        # would read first. The words after it on its line move with it,
        # every gap after it kept: "now" moved 1 px right of "Not" leaves
        # the 19 px to "Yes" that keeps "Yes" a word apart.
        if same_line and x <= moved[id(ordered[i - 1])].x:
            delta = moved[id(ordered[i - 1])].x + 1 - x
            shift += delta
            x += delta
        moved[id(w)] = dataclasses.replace(
            w,
            x=x,
            y=(line_of[id(w)] + 1) * _CONTROL_APART - h // 2,
            width=width,
        )
    return [moved[id(w)] for w in words]


@dataclass
class InterruptRecord:
    """One dialog the runtime answered, kept locally for regression checks."""

    words: list[Any]
    options: list[str]
    chosen: str
    origin: str = ""


@dataclass
class InterruptState:
    """Branch table and per-record firing counts for one runner."""

    table: Any
    portal_origin: str
    max_fires: int = 2
    fire_counts: dict[str, int] = field(default_factory=dict)
    history: list[InterruptRecord] = field(default_factory=list)

    def reset_counts(self) -> None:
        self.fire_counts.clear()


def clear_interrupts(
    *,
    probe: Callable[[], ModalSnapshot | None],
    choose: Callable[[str], None],
    state: InterruptState,
) -> int:
    """Answer every known dialog on screen. Returns how many were answered.

    A dialog is answered only when ``LivingBranchTable.match`` finds exactly
    one branch for the same origin, the exact option set and the approved
    prompt wording (redacted slots are bounded and may not contain hazard
    words such as "not" or "cancel"). Anything else escalates
    ``UNSEEN_MODAL`` without clicking. A branch that fires more than
    ``max_fires`` times for one record escalates ``INTERRUPT_LOOP``.
    """
    answered = 0
    for _ in range(state.max_fires * 8 + 1):
        snap = probe()
        if snap is None:
            return answered
        branch = state.table.match(
            modal_ocr_words=snap.words,
            observed_options=snap.options,
            portal_origin=snap.origin or state.portal_origin,
        )
        if branch is None:
            raise Escalation("UNSEEN_MODAL", "no approved branch", snapshot=snap)
        count = state.fire_counts.get(branch.branch_id, 0) + 1
        state.fire_counts[branch.branch_id] = count
        if count > state.max_fires:
            raise Escalation("INTERRUPT_LOOP", branch.branch_id, snapshot=snap)
        choose(branch.chosen_option)
        state.history.append(
            InterruptRecord(
                list(snap.words), list(snap.options), branch.chosen_option, snap.origin
            )
        )
        answered += 1
    raise Escalation("INTERRUPT_LOOP", "dialogs kept appearing")


def step_with_interrupts(
    action: Callable[[], Any],
    *,
    probe: Callable[[], ModalSnapshot | None],
    choose: Callable[[str], None],
    state: InterruptState,
) -> Any:
    """Clear known dialogs, run one UI step, then clear dialogs it opened."""
    clear_interrupts(probe=probe, choose=choose, state=state)
    result = action()
    clear_interrupts(probe=probe, choose=choose, state=state)
    return result


# ---------------------------------------------------------------------------
# Runtime combinator 2: collect_paginated
# ---------------------------------------------------------------------------

#: Written to the clipboard before each copy, so a copy that did nothing reads
#: as "no copy" instead of as the previous item's text. Same pattern as
#: ``openadapt_flow.records.read``.
CLIPBOARD_SENTINEL = "⁣openadapt-demo-synthesis-empty⁣"


class Pager(Protocol):
    """What :func:`collect_paginated` needs from a paged list on screen."""

    def identity_text(self) -> str: ...

    def is_empty(self) -> bool: ...

    def empty_shown(self) -> bool:
        """True when the catalog's empty-list marker is on screen."""
        ...

    # Optional: ``has_item() -> bool``, whether an item shows, its text
    # never read. The empty marker ends a list only with no item shown
    # beside it (:func:`_ends_empty`). Optional: ``empty_without_items() ->
    # bool``, the marker shown and no item, both in one look at the screen.

    def page_digest(self) -> str:
        """Digest of the page as shown. It must change when another item
        takes the screen, even one alike in fields, body and item text
        (its copy control's label), but not when the pointer shows or hides
        a hover-only control."""
        ...

    def read_fields(self) -> dict[str, str]: ...

    def visible_body(self) -> str: ...

    def copy_body(self, sentinel: str) -> str: ...

    # Optional: ``read_page_snapshot() -> (identity_text, fields, body,
    # digest)`` reads all of them from one look at the screen, with
    # ``digest == item_digest_of(fields, body)``. It may add a fifth value,
    # the item's own stable text (``item_text``), and then
    # ``digest == item_digest_of(fields, body, item_text)``. A pager without
    # it is read field by field and its content read again to check it held
    # still.
    #
    # Optional: ``point_at_next()`` moves the pointer onto Next without
    # pressing it, so the item can be checked again before :meth:`advance`
    # presses it there. ``point_at_copy()`` does the same for Copy before
    # :meth:`copy_body`, and ``point_at_body()`` brings the pointer onto the
    # body of an item that is skipped, so a copy label a hover shows tells
    # it apart from the next.

    def next_state(self) -> bool | None:
        """True: Next enabled. False: Next disabled. None: no Next control (scroll)."""
        ...

    def advance(self) -> None: ...

    def wait(self, seconds: float) -> None: ...


def _identity_tokens(value: Any) -> tuple[str, ...]:
    """Case-folded words of ``value``; ``_`` and punctuation separate words."""
    return tuple(re.findall(r"[^\W_]+", str(value).casefold()))


def _identity_words(value: Any) -> tuple[str, ...]:
    """Words of ``value`` under the case rule of :func:`_identity_matches`.

    A plain word is case-folded; a word with a digit in it, an identifier,
    keeps its case, so "aB12" and "Ab12" stay two values.
    """
    return tuple(
        w if any(c.isdigit() for c in w) else w.casefold()
        for w in re.findall(r"[^\W_]+", str(value))
    )


def _phrase_pattern(value: str) -> str | None:
    parts = _identity_tokens(value)
    if not parts:
        return None
    return r"(?<![^\W_])" + r"[\W_]+".join(map(re.escape, parts)) + r"(?![^\W_])"


def _cells(line: str) -> list[str]:
    """``line`` split into table cells on tabs and runs of two or more spaces."""
    return re.split(r"\t| {2,}", line)


def _phrase_shown(text: str, value: str) -> bool:
    """True when ``value``'s words appear in ``text`` in order, side by side.

    Only punctuation and spaces may sit between them, so "Garcia-Lopez"
    matches "GARCIA LOPEZ" but "Mary Ann" does not match "Mary Smith Ann".
    "Long" does not match "Longer" and "123" does not match "91234".
    """
    pattern = _phrase_pattern(value)
    return pattern is not None and re.search(pattern, text.casefold()) is not None


def _contains_run(outer: tuple[str, ...], inner: tuple[str, ...]) -> bool:
    n = len(inner)
    return any(outer[i : i + n] == inner for i in range(len(outer) - n + 1))


def _distinct_identity(identity: Mapping[str, Any]) -> list[str]:
    """Identity values with blanks, repeats and contained values removed.

    The same value under two keys is one field, not two, and so is a value
    whose words run inside another's: "Long" adds nothing to "Jane Long".
    Words are compared under the same case rule as :func:`_identity_matches`
    (:func:`_identity_words`): "aB12" and "Ab12" are two values, not one.
    """
    seen: dict[tuple[str, ...], str] = {}
    for value in identity.values():
        tokens = _identity_words(value)
        if tokens and tokens not in seen:
            seen[tokens] = str(value)
    return [
        value
        for tokens, value in seen.items()
        if not any(other != tokens and _contains_run(other, tokens) for other in seen)
    ]


def _identity_matches(identity_text: str, expected: Mapping[str, str]) -> bool:
    """True when every expected value shows as its own contiguous phrase.

    Each value must match a span of the header no other value already used,
    so one displayed name cannot count as two identity fields. Words are
    compared ignoring case ("Maren" matches "MAREN"), except a word with a
    digit in it, an identifier, which must show with its own case: "aB12"
    does not match "Ab12".
    """
    # Words compared one by one under :func:`_identity_words`, the rule
    # :func:`_distinct_identity` keeps values apart by: ``str.casefold``,
    # never a regex's own case folding, which differs from it ("Straße"
    # folds to "strasse"; "KIR" and "Kır" stay two words).
    found = [
        (_identity_words(m.group(0))[0], m.span())
        for m in re.finditer(r"[^\W_]+", identity_text)
    ]
    words = [w for w, _span in found]
    claimed: list[tuple[int, int]] = []
    values = sorted(expected.values(), key=lambda v: -len(_identity_tokens(v)))
    for value in values:
        want = _identity_words(value)
        if not want:
            return False
        n = len(want)
        for i in range(len(words) - n + 1):
            if tuple(words[i : i + n]) != want:
                continue
            span = (found[i][1][0], found[i + n - 1][1][1])
            if all(span[1] <= a or span[0] >= b for a, b in claimed):
                claimed.append(span)
                break
        else:
            return False
    return True


def _compact(text: str) -> str:
    """Letters and digits only, case-folded, for matching status words."""
    return re.sub(r"[\W_]+", "", text.casefold())


def _space_breaks(text: str) -> set[int]:
    """Offsets into ``text`` without spaces at which ``text`` had a space."""
    breaks: set[int] = set()
    offset = 0
    for ch in text:
        if ch == " ":
            breaks.add(offset)
        else:
            offset += 1
    return breaks


def _copy_matches(copied: str, visible: str, *, ocr_spacing: bool = False) -> bool:
    """True when a copied body says what the screen shows.

    Both are compared with each run of spacing made one space. Screen text
    read by OCR (``ocr_spacing``) often loses or gains the space between two
    words, so there a difference in spacing alone also passes, except next
    to a digit: "1 25 mg" and "125 mg" are different doses. Any other
    difference (a lost decimal point, a changed digit) fails the copy.
    """
    a, b = " ".join(copied.split()), " ".join(visible.split())
    if a == b:
        return True
    joined = a.replace(" ", "")
    if not ocr_spacing or joined != b.replace(" ", ""):
        return False
    gap_shifts = _space_breaks(a) ^ _space_breaks(b)
    return not any(joined[i - 1].isdigit() or joined[i].isdigit() for i in gap_shifts)


def _poll(
    pager: Any, check: Callable[[], bool], settle_polls: int, settle_s: float
) -> bool:
    """True once ``check`` passes, waiting ``settle_s`` between tries."""
    for _poll_no in range(settle_polls):
        if check():
            return True
        pager.wait(settle_s)
    return check()


#: Between a page digest's stable part and the digest of the copy controls
#: shown when it was taken (see :func:`page_digest_of`).
_SHOWN_COPY = "+shown-copy:"


def page_digest_of(stable: str, shown_copy: str = "") -> str:
    """A page digest: ``stable``, and ``shown_copy`` when a copy control shows.

    ``stable`` digests what reads the same whether the pointer is over the
    item or not; ``shown_copy`` digests the copy controls on screen, '' for
    none. See :func:`_same_page`.
    """
    return f"{stable}{_SHOWN_COPY}{shown_copy}" if shown_copy else stable


def _same_page(a: str, b: str) -> bool:
    """Whether two page digests show the same item.

    Their stable parts must agree. The copy controls shown count only when
    some show in both reads: one shown only on hover comes and goes with
    the pointer, while one shown throughout that changes its label ("Copy
    note 1" to "Copy note 2"), or another one taking its place, is another
    item.
    """
    a_stable, _sep, a_copy = a.partition(_SHOWN_COPY)
    b_stable, _sep, b_copy = b.partition(_SHOWN_COPY)
    return a_stable == b_stable and (not a_copy or not b_copy or a_copy == b_copy)


def _next_page_loaded(pager: Any, digest: str) -> bool:
    """True once the page after Next is on screen.

    That is rows that differ from the page before, or the catalog's
    empty-list marker. The old rows being gone proves nothing: a page still
    loading shows no rows either.
    """
    if pager.empty_shown():
        return True
    return not pager.is_empty() and not _same_page(pager.page_digest(), digest)


def _next_page_shown_on_hover(pager: Any, digest: str) -> bool:
    """True when the page after Next differs from ``digest`` only in a copy
    control a hover shows ("Copy note 2" after "Copy note 1", hidden until
    the pointer is over the item).

    Only for a pager with ``point_at_copy``, once a hover showed the copy
    control on the page before (``digest`` has it) and none shows now: the
    pointer is brought onto the item, as before a copy, and the page read
    again.
    """
    point_at_copy = getattr(pager, "point_at_copy", None)
    if _SHOWN_COPY not in digest or not callable(point_at_copy):
        return False
    if pager.is_empty() or _SHOWN_COPY in pager.page_digest():
        return False
    point_at_copy()
    return _next_page_loaded(pager, digest)


def _item_shown(pager: Any) -> bool:
    """Whether a pager that can tell (``has_item``) shows an item."""
    has_item = getattr(pager, "has_item", None)
    return callable(has_item) and bool(has_item())


def _ends_empty(pager: Any) -> bool:
    """Whether the list shown has ended empty: the empty marker on screen
    and no item beside it, both seen in one look where the pager can take
    one (``empty_without_items``): a marker seen on one frame and no row on
    the next, still loading, is no end. Else the marker, no item for a
    pager that can tell (``has_item``), and no rows counted for one that
    counts them (``item_count``). An item shown with the marker is no end:
    the caller halts ``STALE_PAGE``, never a list cut short before it."""
    atomic = getattr(pager, "empty_without_items", None)
    if callable(atomic):
        return bool(atomic())
    if not pager.empty_shown() or _item_shown(pager):
        return False
    count = getattr(pager, "item_count", None)
    return not callable(count) or int(count()) == 0


def _first_page_loaded(pager: Any, settle_polls: int, settle_s: float) -> None:
    """Wait on the first page for rows or the catalog's empty-list marker.

    A first page with neither is still loading: it escalates ``STALE_PAGE``
    once the wait runs out, rather than reading as an empty list. Only the
    catalog's empty-list marker (``empty_shown``) says a list is empty, so a
    pager with no marker declared never returns an empty list.
    """
    if not _poll(
        pager,
        lambda: not pager.is_empty() or pager.empty_shown(),
        settle_polls,
        settle_s,
    ):
        raise Escalation(
            "STALE_PAGE", "the first page shows neither rows nor the empty marker"
        )


def item_digest_of(fields: Mapping[str, str], body: str, item_text: str = "") -> str:
    """Digest of an item's stable content: its fields, visible body and text.

    ``item_text`` is the item's own visible text (an "Item 2 of 2" label),
    so two items with the same fields and body still differ. Controls shown
    only on hover (a copy button) are no part of it, so a hover leaves it
    unchanged while another item taking the screen does not.
    """
    stable: dict[str, Any] = {"fields": dict(fields), "body": body}
    if item_text:
        stable["item"] = item_text
    content = canonical_json(stable)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _read_item(
    pager: Any, wanted: Callable[[Mapping[str, str]], bool]
) -> tuple[str | None, dict[str, str], str, str]:
    """``(identity_text, fields, body, item_text)`` of the item on screen.

    From one snapshot when the pager has ``read_page_snapshot``, whose digest
    must be that of the fields, body and item text it returned
    (``STALE_PAGE``). Else field by field, with no identity (None), no item
    text and the body only when ``wanted(fields)``: the caller reads the
    content again to check it.
    """
    snapshot = getattr(pager, "read_page_snapshot", None)
    if callable(snapshot):
        identity_text, fields, body, digest, *rest = snapshot()
        fields, body = dict(fields), str(body)
        item_text = str(rest[0]) if rest else ""
        if digest != item_digest_of(fields, body, item_text):
            raise Escalation("STALE_PAGE", "snapshot digest is not its content")
        return str(identity_text), fields, body, item_text
    fields = dict(pager.read_fields())
    return None, fields, pager.visible_body() if wanted(fields) else "", ""


def _point_at_next(
    pager: Any,
    state: bool | None,
    expected: Mapping[str, str],
    require_same: Callable[[str], None],
    digest: str | None = None,
) -> None:
    """Bring the pointer onto Next, then check the page is still the one read.

    Only for a pager with ``point_at_next`` and a Next control shown
    (``state`` True). A page that switches items as the pointer arrives
    (on ``pointerenter``, before the press) would have the next item's Next
    pressed and that item skipped: it halts ``WRONG_RECORD`` or
    ``STALE_PAGE`` (``require_same``) before anything is pressed.

    The page digest is compared across the hover as well, item text or
    not: two items alike in fields, body and item text may differ only
    there (in their copy control's label). A pager's page digest leaves out
    whether a hover-only copy control is shown, so the pointer leaving it
    changes nothing. It is compared with ``digest``, the one taken when the
    item was first read, when given: a baseline taken now could already be
    another item's.
    """
    point = getattr(pager, "point_at_next", None)
    if state is not True or not callable(point):
        return
    page_digest = getattr(pager, "page_digest", None)
    if not callable(page_digest):
        page_digest = None
    before = digest if digest is not None else (page_digest() if page_digest else None)
    point()
    if not _identity_matches(pager.identity_text(), expected):
        raise Escalation(
            "WRONG_RECORD", "identity header changed as the pointer reached Next"
        )
    if page_digest and before is not None and not _same_page(page_digest(), before):
        raise Escalation("STALE_PAGE", "page changed as the pointer reached Next")
    require_same("page changed as the pointer reached Next")


def collect_paginated(
    pager: Pager,
    *,
    identity: Mapping[str, str],
    skip_statuses: Sequence[str] = ("in error",),
    status_field: str = "status",
    max_pages: int = 50,
    copy_retries: int = 2,
    settle_polls: int = 40,
    settle_s: float = 0.05,
    ocr_spacing: bool = False,
) -> list[dict[str, str]]:
    """Read every item of a paged list, one page at a time.

    On every page: the identity header must show all of ``identity`` (at
    least two fields, for example last name plus first name or MRN), or the
    run escalates ``WRONG_RECORD``. The page content digest must differ from
    every page already read (``STALE_PAGE``). The header, fields and
    visible body come from one snapshot when the pager can take one (see
    :func:`_read_item`). Once they are read, the header and digest are
    checked again, and the item's content (:func:`item_digest_of`) is read
    again and must match; after the copy the header and the content are
    checked once more, before Next is looked at, and again once its state is
    read, before Next is clicked or the list ends. A page that changed
    meanwhile halts ``WRONG_RECORD`` or ``STALE_PAGE`` instead of filing its
    content under the record checked before, ending the list on the next
    item's disabled Next, or clicking the next item's Next and skipping it.
    The page digest must also hold across the Next lookup (``STALE_PAGE``).
    A pager with ``point_at_next`` has the pointer brought onto Next first,
    and the header and item checked again, before Next is pressed: a page
    that switches items as the pointer arrives is caught. A pager with
    ``point_at_copy`` has the pointer brought onto the body before the copy,
    and the copy controls a hover shows then are the item's from there on:
    one that turns into another item's as it is pressed halts ``STALE_PAGE``.
    Items whose status is in ``skip_statuses`` are skipped (with
    ``point_at_body``, after the pointer is brought onto their body, so a
    copy label a hover shows is in their page digest). The body is copied through the clipboard
    with a sentinel written first; a copy that leaves the sentinel or differs
    from the visible body in anything but spacing is retried, then escalates
    ``STALE_CLIPBOARD``. ``copy_retries=0`` (a copy control that commits)
    never clicks twice. ``ocr_spacing`` says the visible body was read by
    OCR (see :func:`_copy_matches`).
    The list ends when Next is disabled, or, with no Next control, when
    scrolling no longer changes the page. On the first page and after Next,
    the run waits for rows or the catalog's empty-list marker; a page with
    neither escalates ``STALE_PAGE`` instead of ending the list early (see
    :func:`_first_page_loaded`). Only the marker ends a list with no rows.
    The identity header is checked again once the first page has loaded.
    Each item, and each status comparison, is charged to the running
    program's work budget.
    """
    expected = {str(i): v for i, v in enumerate(_distinct_identity(identity))}
    if len(expected) < 2:
        raise Escalation("WEAK_IDENTITY", "need at least two identity fields")
    skip_statuses = _status_list(skip_statuses, "skip_statuses")
    _charge_work(len(skip_statuses))
    skip = {_compact(s) for s in skip_statuses}
    items: list[dict[str, str]] = []
    seen_digests: set[str] = set()
    for page_no in loop_guard(max_iters=max(max_pages, 0) + 1):
        if not _identity_matches(pager.identity_text(), expected):
            raise Escalation("WRONG_RECORD", "identity header does not match")
        if page_no == 0:
            _first_page_loaded(pager, settle_polls, settle_s)
            # Another record may have finished loading during the wait.
            if not _identity_matches(pager.identity_text(), expected):
                raise Escalation("WRONG_RECORD", "identity header does not match")
        if pager.is_empty():
            # An empty list ends the run only with the empty marker shown,
            # no item beside it, for the same record.
            if not _ends_empty(pager):
                raise Escalation("STALE_PAGE", "the page shows no rows")
            if not _identity_matches(pager.identity_text(), expected):
                raise Escalation("WRONG_RECORD", "identity header does not match")
            break
        if page_no >= max_pages:
            # No page allowed (max_pages=0): a list with an item on screen is
            # never read, nothing copied.
            raise Escalation("LOOP_GUARD_EXCEEDED", f"max_pages={max_pages}")
        # Taken once, as the item is first read: every later check compares
        # with it, so a page that changed during a later read is never
        # taken as the baseline. Only the copy controls shown are added,
        # the first time some show (a hover brought them up): from then on
        # they must stay those, or none.
        digest = pager.page_digest()
        if any(
            _same_page(digest, seen)
            and (_SHOWN_COPY in digest) == (_SHOWN_COPY in seen)
            for seen in seen_digests
        ):
            # The same page again (A -> B -> A included): never copy it twice.
            # A page whose copy control shows in only one of the two reads
            # is told apart once a hover has brought it up (below).
            raise Escalation("STALE_PAGE", "page was already read")

        def same_page(now: str) -> bool:
            nonlocal digest
            if not _same_page(now, digest):
                return False
            if _SHOWN_COPY not in digest:
                digest = now
            return True

        def wanted_item(fields: Mapping[str, str]) -> bool:
            return _compact(fields.get(status_field, "")) not in skip

        def item_now() -> tuple[str | None, dict[str, str], str, str]:
            shown_identity, fields, body, item_text = _read_item(pager, wanted_item)
            if shown_identity is not None and not _identity_matches(
                shown_identity, expected
            ):
                raise Escalation("WRONG_RECORD", "identity header does not match")
            return shown_identity, fields, body, item_text

        _shown, fields, body, item_text = item_now()
        content = item_digest_of(fields, body, item_text)

        def require_same_item(why: str) -> None:
            # The item's own fields, body and text, read again: the page
            # digest alone misses fields of one item beside the body of
            # another, and a hover-only control changes it.
            if item_digest_of(*item_now()[1:]) != content:
                raise Escalation("STALE_PAGE", why)

        wanted = wanted_item(fields)
        fields.pop(status_field, None)
        # At least one unit per item, even with no statuses to compare.
        _charge_work(max(1, len(skip)))
        if not wanted:
            body = ""
        # The fields and the body must come from the page whose header and
        # digest were checked: a record or page that changed while they were
        # read is refused, even on the last page. Checked before the copy,
        # whose hover may show controls that change the page digest.
        if not _identity_matches(pager.identity_text(), expected):
            raise Escalation("WRONG_RECORD", "identity header changed during the read")
        if not same_page(pager.page_digest()):
            raise Escalation("STALE_PAGE", "page changed during the read")
        require_same_item("item changed during the read")
        point_at_copy = getattr(pager, "point_at_copy", None)
        hover_copy = wanted and callable(point_at_copy)
        point_at_body = getattr(pager, "point_at_body", None)

        def hover_checked(point: Callable[[], None]) -> None:
            # A copy control shown only on hover is seen before it is
            # pressed: one that turns into another item's as it is pressed
            # ("Copy note 1" gone, "Copy note 2" shown) is caught. The
            # pointer rests on Copy itself, so a page that changes as it
            # arrives there (on Copy's own pointerenter) is caught too.
            point()
            if not same_page(pager.page_digest()):
                raise Escalation("STALE_PAGE", "page changed as Copy came up")
            # The hover may change what the page digest leaves out: the
            # record and the item are checked again before Copy is pressed.
            if not _identity_matches(pager.identity_text(), expected):
                raise Escalation("WRONG_RECORD", "identity header changed on hover")
            require_same_item("item changed as Copy came up")

        def point_at_copy_checked() -> None:
            hover_checked(point_at_copy)

        if hover_copy:
            point_at_copy_checked()
        elif not wanted and callable(point_at_copy) and callable(point_at_body):
            # A skipped item is never copied, but a hover over its body shows
            # the copy label it may be told apart by only ("Copy note 2"
            # after "Copy note 1", both in error): its page digest has it.
            hover_checked(point_at_body)
        # The page as read, its copy control's label included once a hover
        # showed it: "Copy note 2" after "Copy note 1" is a new page.
        if any(_same_page(digest, seen) for seen in seen_digests):
            raise Escalation("STALE_PAGE", "page was already read")
        seen_digests.add(digest)
        if wanted:
            # Two items alike in fields, body and item text may differ only
            # in the page digest (their copy control's label): a copy that
            # brought up the next one shows only there. The page digest
            # leaves out a hover-only copy control coming and going.
            text = None
            for attempt in range(copy_retries + 1):
                if hover_copy and attempt:
                    # Every press is from a pointer brought onto Copy and
                    # checked there; the first one's was, above.
                    point_at_copy_checked()
                copied = pager.copy_body(CLIPBOARD_SENTINEL)
                if copied != CLIPBOARD_SENTINEL and _copy_matches(
                    copied, body, ocr_spacing=ocr_spacing
                ):
                    text = copied
                    break
                pager.wait(settle_s)
            if text is None:
                raise Escalation("STALE_CLIPBOARD", "copy did not match the page")
            # The copy matches the checked body; the record must still be
            # the one checked once it is taken.
            if not _identity_matches(pager.identity_text(), expected):
                raise Escalation(
                    "WRONG_RECORD", "identity header changed during the copy"
                )
            if not same_page(pager.page_digest()):
                raise Escalation("STALE_PAGE", "page changed during the copy")
            items.append({**fields, "text": text})
        # A copy that brought up the next item must not have its Next state
        # end the list: the item on screen must still be the one read.
        require_same_item("item changed during the copy")
        state = pager.next_state()
        # The Next state must be the read item's, on this record: an item
        # that changed while Next was looked at would end the list on its
        # disabled Next, or have its own enabled Next clicked and be skipped.
        if not _identity_matches(pager.identity_text(), expected):
            raise Escalation(
                "WRONG_RECORD", "identity header changed during the Next lookup"
            )
        if not same_page(pager.page_digest()):
            raise Escalation("STALE_PAGE", "page changed during the Next lookup")
        require_same_item("item changed during the Next lookup")
        if state is False:
            break
        if state is True and page_no + 1 >= max_pages:
            # The last page allowed is read and Next is still enabled: never
            # turned to a page past the bound.
            raise Escalation("LOOP_GUARD_EXCEEDED", f"max_pages={max_pages}")
        _point_at_next(pager, state, expected, require_same_item, digest)
        pager.advance()
        if not _poll(
            pager, lambda: _next_page_loaded(pager, digest), settle_polls, settle_s
        ):
            # A page told apart only by a copy label a hover shows is looked
            # for first, in scroll mode too: the page "stopped moving" may be
            # the next one with its label hidden.
            if _next_page_shown_on_hover(pager, digest):
                if page_no + 1 >= max_pages:
                    raise Escalation("LOOP_GUARD_EXCEEDED", f"max_pages={max_pages}")
                continue
            if (
                state is None
                and not pager.is_empty()
                and _same_page(pager.page_digest(), digest)
            ):
                # Scroll mode: the page stopped moving, so the list ended,
                # on this record: a scroll that turned only the identity
                # header is another record's page.
                if not _identity_matches(pager.identity_text(), expected):
                    raise Escalation("WRONG_RECORD", "identity header does not match")
                break
            raise Escalation("STALE_PAGE", "Next did not load a new page")
        if page_no + 1 >= max_pages:
            # Scroll mode, the last page allowed read: the scroll was a probe
            # of whether the list ends. One that brought up the empty marker,
            # no item beside it, for the same record, ended it on that page;
            # any other brought up a page past the bound, never read.
            if pager.is_empty() and _ends_empty(pager):
                if not _identity_matches(pager.identity_text(), expected):
                    raise Escalation("WRONG_RECORD", "identity header does not match")
                break
            raise Escalation("LOOP_GUARD_EXCEEDED", f"max_pages={max_pages}")
    return items


# ---------------------------------------------------------------------------
# Runtime combinator 3: collect_list_and_detail
# ---------------------------------------------------------------------------


class ListDetailPager(Protocol):
    """What :func:`collect_list_and_detail` needs from a list with detail pages."""

    def identity_text(self) -> str:
        """Identity header on the list page."""
        ...

    def detail_identity_text(self) -> str:
        """Identity header on a detail page."""
        ...

    def is_empty(self) -> bool: ...

    def empty_shown(self) -> bool:
        """True when the catalog's empty-list marker is on screen."""
        ...

    def page_digest(self) -> str:
        """Digest of the list page's items, in order. Rows alike in text
        but not in what they are (two "View detail" links to different
        items) must give different digests."""
        ...

    def item_count(self) -> int: ...

    def list_snapshot(self) -> tuple[int, str]:
        """``(item_count(), page_digest())`` read off one look at the list:
        the rows counted are the rows the digest describes."""
        ...

    def open_item(
        self,
        index: int,
        digest: str | None = None,
        identity: Mapping[str, str] | None = None,
    ) -> None:
        """Open row ``index`` of the list as it reads when the press is
        sent, after any dialog is answered, only while that list still
        reads as ``digest``: one reordered or shortened meanwhile halts
        ``STALE_PAGE``, nothing opened. The list's identity header must
        show ``identity``, the record the caller checked the list for,
        before the pointer moves and again last before the press (with
        none given, read the same with the pointer on the row as before it
        moved), or this halts ``WRONG_RECORD`` with nothing pressed: a
        header turned to another record before the pointer came is never
        taken for the one meant."""
        ...

    def detail_ready(self) -> bool:
        """True once a detail page is on screen."""
        ...

    def detail_digest(self) -> str:
        """Digest of the detail on screen: ``detail_digest_of(read_detail())``."""
        ...

    def read_detail(self) -> dict[str, str]: ...

    def read_detail_snapshot(self) -> tuple[str, dict[str, str]]:
        """``(detail_identity_text(), read_detail())`` read off one look at
        the detail: the record the header names is the record the fields
        were read from."""
        ...

    def detail_digest_of(self, fields: Mapping[str, str]) -> str:
        """The digest :meth:`detail_digest` gives for a detail showing ``fields``."""
        ...

    def back(self) -> None:
        """Return from a detail page to the list page it was opened from."""
        ...

    def next_state(self) -> bool | None:
        """True: Next enabled. False: Next shown disabled. None: no Next shown."""
        ...

    def advance(self) -> None: ...

    def wait(self, seconds: float) -> None: ...


def _has_phrase(text: str, phrase: str) -> bool:
    """True when ``phrase`` is a whole phrase of ``text``, or all of it."""
    if _compact(text) == _compact(phrase):
        return True  # OCR text may have lost its spaces
    escaped = re.escape(" ".join(phrase.casefold().split()))
    pattern = r"(?<![\w-])" + escaped + r"(?![\w-])"
    return re.search(pattern, " ".join(text.casefold().split())) is not None


def collect_list_and_detail(
    pager: ListDetailPager,
    *,
    identity: Mapping[str, str],
    skip_statuses: Sequence[str] = ("in error",),
    status_fields: Sequence[str] = ("status",),
    max_pages: int = 50,
    max_items_per_page: int = 100,
    settle_polls: int = 40,
    settle_s: float = 0.05,
) -> list[dict[str, str]]:
    """Open every item of a paged list, read its detail page, and come back.

    On every list page the identity header must show all of ``identity`` (at
    least two distinct fields, each its own phrase) or the run escalates
    ``WRONG_RECORD``, and the page digest must differ from every page already
    read (``STALE_PAGE``). For each
    item: record the detail on screen, if any, open the item, wait for a
    detail page whose digest differs from both that one and the previous
    item's (``STALE_DETAIL``), check the detail page's identity header the
    same way, read its fields and its header again in one look
    (``read_detail_snapshot``), that header checked too, so fields read off
    another record never pass under a header checked apart from them, check
    the digest again and check
    that the digest of the fields read is the one that passed, so the
    fields belong to the checked detail, go back, and wait until the list page digest
    equals the one recorded before the item was opened (``LOST_PLACE``).
    An item is skipped when any of
    ``status_fields`` contains one of ``skip_statuses`` as a whole phrase;
    status fields are dropped from the output. Each item, field read and
    status comparison is charged to the running program's work budget. A
    row is opened only while the list still reads as it did when counted
    (``STALE_PAGE``): one reordered meanwhile never opens another item in
    its place. Back
    must land on this record's list: same rows and same identity header
    (``WRONG_RECORD``), checked again once Next's state is read, before the
    list ends or Next is clicked. The list ends only when
    Next is shown disabled. A list with no Next control at all counts as one
    page only on the first page; a Next control that vanishes later
    escalates ``NEXT_UNKNOWN``. On the first page and after Next, the run
    waits for rows or the catalog's empty-list marker; a page with neither
    escalates ``STALE_PAGE`` instead of ending the list early, as does a
    page whose rows are gone by the time they are counted. The identity
    header is checked again once the first page has loaded.
    """
    expected = {str(i): v for i, v in enumerate(_distinct_identity(identity))}
    if len(expected) < 2:
        raise Escalation("WEAK_IDENTITY", "need at least two identity fields")
    skip_statuses = _status_list(skip_statuses, "skip_statuses")
    status_fields = _status_list(status_fields, "status_fields")

    def poll(check: Callable[[], bool]) -> bool:
        return _poll(pager, check, settle_polls, settle_s)

    def skipped(fields: dict[str, str]) -> bool:
        statuses = []
        for name in status_fields:
            _charge_work()
            statuses.append(fields.pop(name, ""))
        hit = False
        for value in statuses:
            for status in skip_statuses:
                _charge_work()
                hit = hit or _has_phrase(value, status)
        return hit

    items: list[dict[str, str]] = []
    seen_digests: set[str] = set()
    # The detail read last, kept across pages: page 2 restoring page 1's
    # last detail after a dead click is as stale as any other.
    prev_detail: str | None = None
    for page_no in loop_guard(max_iters=max(max_pages, 0) + 1):
        if not _identity_matches(pager.identity_text(), expected):
            raise Escalation("WRONG_RECORD", "list identity header does not match")
        if page_no == 0:
            _first_page_loaded(pager, settle_polls, settle_s)
            # Another record may have finished loading during the wait.
            if not _identity_matches(pager.identity_text(), expected):
                raise Escalation("WRONG_RECORD", "list identity header does not match")
        if pager.is_empty():
            # An empty list ends the run only with the empty marker shown,
            # no item beside it, for the same record.
            if not _ends_empty(pager):
                raise Escalation("STALE_PAGE", "the page shows no rows")
            if not _identity_matches(pager.identity_text(), expected):
                raise Escalation("WRONG_RECORD", "list identity header does not match")
            break
        if page_no >= max_pages:
            # No page allowed (max_pages=0): no row is read, none opened.
            raise Escalation("LOOP_GUARD_EXCEEDED", f"max_pages={max_pages}")
        # Rows counted, digest and the rows opened are one list: the count
        # and digest from one look, and each row opened only on a list that
        # still reads as that digest (open_item).
        count, digest = pager.list_snapshot()
        if digest in seen_digests:
            # The same page again (A -> B -> A included): never read it twice.
            raise Escalation("STALE_PAGE", "page was already read")
        seen_digests.add(digest)
        if count > max_items_per_page:
            raise Escalation("LOOP_GUARD_EXCEEDED", "too many items on one page")
        if count == 0:
            # Rows were seen a moment ago: no rows now is an end of the list
            # only with the empty marker shown and no item beside it, both in
            # one look (_ends_empty), for the same record.
            if not _ends_empty(pager):
                raise Escalation("STALE_PAGE", "the page shows no rows")
            if not _identity_matches(pager.identity_text(), expected):
                raise Escalation("WRONG_RECORD", "list identity header does not match")
            break
        for index in range(count):
            # At least one unit per item, even with no status fields.
            _charge_work()
            # The detail on screen just before this click (a master-detail
            # page still showing another item, or the one Back restored) and
            # the detail read last are both stale: a click that did nothing
            # never passes for a fresh detail. An item already shown
            # unchanged halts STALE_DETAIL: its freshness cannot be seen.
            shown = pager.detail_digest() if pager.detail_ready() else None
            stale = {d for d in (shown, prev_detail) if d is not None}
            # The row at ``index`` is the one counted on the list read, only
            # while the list is still that list, asked after every other
            # look: rows reordered meanwhile (and restored on Back) would
            # open another item in its place. The pager checks it once more
            # right before the press, after any dialog it answers first.
            if pager.list_snapshot() != (count, digest):
                raise Escalation("STALE_PAGE", "list changed before the item opened")
            pager.open_item(index, digest, expected)
            # Keep the digest that passed: the fields must come from it, so a
            # pane that shows the new item for a moment and then reverts is
            # caught by the check after the read.
            fresh: list[str] = []

            def fresh_detail() -> bool:
                if not pager.detail_ready():
                    return False
                seen = pager.detail_digest()
                if seen in stale:
                    return False
                fresh[:] = [seen]
                return True

            if not poll(fresh_detail):
                raise Escalation("STALE_DETAIL", "detail page did not load")
            if not _identity_matches(pager.detail_identity_text(), expected):
                raise Escalation(
                    "WRONG_RECORD", "detail identity header does not match"
                )
            prev_detail = fresh[0]
            # The header and the fields from one look: a header checked in
            # another (record A shown again for it) never vouches for
            # fields read off record B.
            header, fields = pager.read_detail_snapshot()
            if not _identity_matches(header, expected):
                raise Escalation(
                    "WRONG_RECORD", "detail identity header changed during the read"
                )
            if pager.detail_digest() != prev_detail:
                raise Escalation("STALE_DETAIL", "detail changed during the read")
            # The fields themselves must be the detail that passed: a read
            # that saw another item while both looks saw this one (A, B, A)
            # is refused.
            if pager.detail_digest_of(fields) != prev_detail:
                raise Escalation(
                    "STALE_DETAIL", "fields read are not the detail that loaded"
                )
            if not skipped(fields):
                items.append(fields)
            pager.back()
            if not poll(lambda: pager.page_digest() == digest):
                raise Escalation("LOST_PLACE", "back did not return to the same page")
            # Rows alike on two records' lists: Back must land on this one.
            if not _identity_matches(pager.identity_text(), expected):
                raise Escalation(
                    "WRONG_RECORD", "list identity header changed after back"
                )
        state = pager.next_state()
        # The Next state must be this record's page: one that changed while
        # Next was looked at would end the list or turn another page.
        if not _identity_matches(pager.identity_text(), expected):
            raise Escalation(
                "WRONG_RECORD", "list identity header changed during the Next lookup"
            )
        if pager.page_digest() != digest:
            raise Escalation("STALE_PAGE", "page changed during the Next lookup")
        if state is False:
            break
        if state is None:
            if page_no == 0:
                break
            raise Escalation("NEXT_UNKNOWN", "Next control is gone")
        if page_no + 1 >= max_pages:
            # The last page allowed is read and Next is still enabled: never
            # turned to a page past the bound.
            raise Escalation("LOOP_GUARD_EXCEEDED", f"max_pages={max_pages}")

        def same_page(why: str) -> None:
            if pager.page_digest() != digest:
                raise Escalation("STALE_PAGE", why)

        _point_at_next(pager, state, expected, same_page)
        pager.advance()
        if not poll(lambda: _next_page_loaded(pager, digest)):
            raise Escalation("STALE_PAGE", "Next did not load a new page")
    return items


# ---------------------------------------------------------------------------
# Playwright anchor kernel
# ---------------------------------------------------------------------------


#: Wait until nothing is marked ``aria-busy`` and the page has not changed for
#: ``quiet_ms``: the screen has settled, the way a person waits for it.
_SETTLE_JS = """
async ([quietMs, maxMs]) => {
  const start = Date.now();
  while (document.querySelector('[aria-busy="true"]') && Date.now() - start < maxMs) {
    await new Promise(r => setTimeout(r, 10));
  }
  await new Promise(resolve => {
    let timer = null;
    const obs = new MutationObserver(() => {
      clearTimeout(timer);
      timer = setTimeout(done, quietMs);
    });
    function done() { obs.disconnect(); resolve(); }
    obs.observe(document.body || document.documentElement,
      {subtree: true, childList: true, characterData: true, attributes: true});
    timer = setTimeout(done, quietMs);
    setTimeout(done, maxMs);
  });
}
"""


#: True when a visible, non-empty error message is on screen, or a visible
#: control marked ``aria-invalid="true"`` (an input has no text of its own).
#: Messages inside a dialog count only when ``inModal`` is set. A catalog
#: anchor the program reads (a status line) is exempt unless it says it is an
#: error: an alert role, ``aria-invalid``, an error class, or failure wording.
_ERROR_BANNER_JS = """
([errorSel, modalSel, anchorSels, inModal]) => {
  const failure = /\\b(error|errors|failed|failure|invalid|denied|refused|rejected|unable|cannot|could not|not saved|not allowed)\\b/i;
  const explicit = el => el.getAttribute('role') === 'alert'
    || el.getAttribute('aria-invalid') === 'true'
    || el.matches('.error, .alert-danger, .alert-error, .error-message, .validation-error')
    || failure.test(el.innerText || '');
  return [...document.querySelectorAll(errorSel)].some(el => {
    if (!el.getClientRects().length) return false;
    const st = getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none') return false;
    const invalid = el.getAttribute('aria-invalid') === 'true';
    if (!invalid && !(el.innerText || '').trim()) return false;
    if (modalSel && el.closest(modalSel) && !inModal) return false;
    const anchored = anchorSels.some(s => { try { return el.matches(s); } catch (e) { return false; } });
    return !anchored || explicit(el);
  });
}
"""

#: HTTP methods that may change data on the server.
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


#: Keys of a JSON write answer that report an application error.
_REFUSAL_KEYS = ("error", "errors", "rejected", "failure")
#: ``status`` values of a JSON write answer that report one.
_REFUSAL_STATUSES = frozenset(("error", "failed", "failure", "rejected", "refused"))


def _write_body_refused(body: str) -> bool:
    """True when a 2xx write answer's JSON body says the write failed:
    ``{"ok": false}``, ``{"success": false}``, a non-empty ``error`` or a
    failure status. A body that is not JSON is judged by the screen."""
    try:
        data = json.loads(body)
    except ValueError:
        return False
    if not isinstance(data, Mapping):
        return False
    if data.get("ok") is False or data.get("success") is False:
        return True
    if any(data.get(k) for k in _REFUSAL_KEYS):
        return True
    status = data.get("status")
    return isinstance(status, str) and status.strip().casefold() in _REFUSAL_STATUSES


def _origin_of(url: str) -> str:
    parts = urllib.parse.urlsplit(str(url))
    return f"{parts.scheme}://{parts.netloc}" if parts.netloc else ""


#: What DevTools finds at a point (:func:`_flat_tree_node`): the element
#: hit there (its ``backendNodeId``, in a closed shadow root too), the text
#: of the control it is in (the element itself when in none), case kept,
#: only what shows, whether it, or a box around it inside a closed shadow
#: root (up through the slot a light-DOM node renders in), is a control of
#: its own (:func:`_is_control`), and whether it takes a press (False only
#: for such a control, or a closed disabled fieldset, that is disabled: a
#: row is pressed beside it, nothing on it), and what holds it there
#: (:func:`_hit_held`): the nodes from it up the flat tree, and the role,
#: name and description Chromium gives the control, with the text laid out
#: in each node they come from.
FlatHit = tuple[int, str, bool, bool, Any]

#: A point locked on before the pointer comes (``_lock_on``): ``(x, y, hit,
#: chain, px, py, offsets, node)``, ``node`` what DevTools hits there
#: (:data:`FlatHit`, :data:`_NO_DEVTOOLS` with none).
Aimed = tuple[float, float, Any, Any, float, float, list[list[float]], Any]

#: What :meth:`PlaywrightAnchorKernel._flat_clear` gives where the browser
#: has no DevTools: the scripts' own walks still ran.
_NO_DEVTOOLS = -1


def _end_watch(page: Any) -> None:
    """End any watch :data:`_WATCH_JS` left on ``page`` (:data:`_UNWATCH_JS`);
    nothing when the page already went."""
    from playwright.sync_api import Error as PlaywrightError

    with contextlib.suppress(PlaywrightError):
        page.evaluate(_UNWATCH_JS)


def _let_go(handles: Iterable[Any]) -> None:
    """Dispose of each browser handle in ``handles`` (None, and any value
    that is no handle, a marker a look returned, skipped): a look that only
    reads leaves none behind in the browser, however often it is taken.
    One whose page or document already went is gone anyway."""
    from playwright.sync_api import Error as PlaywrightError

    for handle in handles:
        if callable(getattr(handle, "dispose", None)):
            with contextlib.suppress(PlaywrightError):
                handle.dispose()


@contextlib.contextmanager
def _watched(page: Any) -> Iterator[list[Any]]:
    """The page watched (:data:`_WATCH_JS`) for the queries in the block,
    which put each handle they make in the list given, as they make it:
    however the block ends, a query refused halfway too, the watch ends,
    its setters put back, and every handle made is let go."""
    made: list[Any] = []
    try:
        page.evaluate(_WATCH_JS)
        yield made
    finally:
        _end_watch(page)
        _let_go(made)


def _let_go_aim(aimed: Any) -> None:
    """Let go of the element hit and the chain a point aimed at holds
    (:meth:`PlaywrightAnchorKernel._aim`, :data:`Aimed`); nothing for
    none."""
    if aimed is not None:
        _let_go(aimed[2:4])


class PlaywrightAnchorKernel:
    """The ``ctx`` a program runs against: anchor calls on a Playwright page.

    Two counters let the runner decide whether a row may be retried or
    committed: ``commits_sent`` counts clicks on controls the catalog marks
    ``commits``; ``rejections`` counts error messages seen on screen, write
    requests the server answered with an HTTP error, write requests that
    failed in transit and writes still unanswered when the screen settled.
    Both only grow.

    The page may hold record data only while it is on the authorized origin:
    ``authorized_origin``, or else the origin of the first URL passed to
    :meth:`goto`, pinned before the browser navigates. Every anchor action
    checks it first, so a redirect or navigation to another site halts with
    ``CROSS_ORIGIN`` before anything is typed, clicked or read there. The
    control is then resolved to an element handle, which belongs to one
    document, and that document's origin is checked again before the action
    goes to it; a navigation away while the control was awaited also halts
    with ``CROSS_ORIGIN``. A handle never acts on a replacement page.
    """

    def __init__(
        self,
        page: Any,
        catalog: AnchorCatalog,
        interrupts: InterruptState,
        *,
        today: DateParam | None = None,
        timeout_ms: int = 5000,
        quiet_ms: int = 40,
        authorized_origin: str | None = None,
        write_settle_ms: int = 3000,
    ) -> None:
        self.quiet_ms = quiet_ms
        self.page = page
        self.catalog = catalog
        self.interrupts = interrupts
        self.today = today or DateParam(dt.date.today())
        self.timeout_ms = timeout_ms
        self.write_settle_ms = write_settle_ms
        self.commits_sent = 0
        self.rejections = 0
        #: The page origin the catalog's portal_origin stands for.
        self.bound_origin: str | None = (
            _origin_of(authorized_origin) if authorized_origin else None
        )
        #: Called just before a committing click is dispatched; the runner
        #: uses it to write a durable write-intent marker first.
        self.before_commit: Callable[[], None] | None = None
        #: Where a pager last brought the pointer on the page, pressing
        #: nothing; None once anything else may have moved it (a dialog
        #: answered, a click).
        self.pointer_at: tuple[float, float] | None = None
        #: Where :attr:`pointer_at` is on the control and what was hit there
        #: before the pointer came (:meth:`_lock_on`): the press there checks
        #: it is still the one hit, in the same elements and frames. Its
        #: handles are let go as it is replaced or cleared (:meth:`_rest_at`,
        #: :meth:`_pointer_moved`).
        self.pointer_hit: Any = None
        #: The DevTools session on :attr:`page` (:meth:`_devtools`), and the
        #: page it is on.
        self._devtools_on: tuple[Any, Any] = (None, None)
        #: Whether DevTools may watch the page's DOM since it last rested
        #: (:meth:`_dom_rest`), and the page whose renderer crashed, if any:
        #: a crashed page is never asked to rest (it never answers).
        self._dom_armed = False
        self._crashed: Any = None
        #: How many shadow roots DevTools has pushed (attached to an element
        #: already on the page, closed ones too) or popped, or documents it
        #: replaced, and that count when :meth:`_mark_formdata_heard` last
        #: found the closed roots: unequal, the roots it found are stale.
        self._roots_pushed = 0
        self._roots_marked = -1
        #: Whether the element DevTools hit where the press is aimed, inside
        #: a closed shadow root, is held for the last look (:meth:`_hold_hit`),
        #: and how many shadow roots DevTools had pushed when it was.
        self._held = False
        self._held_roots = 0
        #: Text read since the last committing click, for the row check.
        self.reads_since_commit: list[str] = []
        #: Of those, the lines that were not on screen before the click: the
        #: new text itself, without unchanged lines read alongside it.
        self.fresh_reads_since_commit: list[str] = []
        #: Write requests answered 2xx with no error body since the last
        #: committing click.
        self.writes_confirmed = 0
        self._pending_writes: set[int] = set()
        #: Write requests sent after the last committing click began; only
        #: these can confirm it (not one already in flight before it).
        self._commit_writes: set[int] = set()
        self._answered_writes: list[Any] = []
        self._watch_writes = False
        #: A committing step's write, checked and not yet counted: counted
        #: once, by :meth:`_count_commit`, just before the press.
        self._commit_pending = False
        self._last_reads: dict[str, list[str]] = {}
        self._pre_commit_reads: dict[str, list[str]] = {}
        self._pre_commit_lines: set[str] = set()
        self._pre_commit_screen = ""
        #: The dialog :meth:`probe_modal` last read, as :func:`_modal_layout`
        #: reads it: the one its answer was approved for. Taken, and so
        #: cleared, by :meth:`choose_modal_option`; replaced by each probe.
        self._probed_modal: list[Any] | None = None
        #: Main-frame navigations off the authorized origin; only grows.
        self._left_origin = 0
        #: Every main-frame navigation, on the origin or off it; only grows.
        self._main_navigations = 0
        page.on("request", self._on_request)
        page.on("requestfailed", self._on_request_failed)
        page.on("response", self._on_response)
        page.on("framenavigated", self._on_navigated)

    def _on_request(self, request: Any) -> None:
        if request.method in _WRITE_METHODS:
            self._pending_writes.add(id(request))
            if self._watch_writes:
                self._commit_writes.add(id(request))

    def _on_request_failed(self, request: Any) -> None:
        if request.method in _WRITE_METHODS:
            self._pending_writes.discard(id(request))
            self.rejections += 1

    def _on_response(self, response: Any) -> None:
        # The server answered: the write is no longer in flight. (A fetch
        # whose body is never read gets no ``requestfinished``.)
        self._pending_writes.discard(id(response.request))
        if response.request.method not in _WRITE_METHODS:
            return
        if response.status >= 400:
            self.rejections += 1
        elif id(response.request) in self._commit_writes and (
            200 <= response.status < 300
        ):
            # Bodies are read later, outside the event handler.
            self._answered_writes.append(response)

    def _on_navigated(self, frame: Any) -> None:
        if frame.parent_frame is not None:
            return
        self._main_navigations += 1
        if self.bound_origin is not None and _origin_of(frame.url) != self.bound_origin:
            self._left_origin += 1

    def _check_answered_writes(self) -> None:
        """Count each 2xx write answer as a confirmation or, when its body
        reports an application error, as a rejection."""
        from playwright.sync_api import Error as PlaywrightError

        answered, self._answered_writes = self._answered_writes, []
        for response in answered:
            try:
                body = response.text()
            except PlaywrightError:
                continue  # the body is gone: no confirmation
            if _write_body_refused(body):
                self.rejections += 1
            else:
                self.writes_confirmed += 1

    def settle_writes(self) -> bool:
        """Wait for write requests in flight; True when none is left.

        A write still unanswered after ``write_settle_ms`` has an unknown
        outcome and counts as a rejection.
        """
        waited = 0
        while self._pending_writes and waited < self.write_settle_ms:
            self.page.wait_for_timeout(20)
            waited += 20
        if self._pending_writes:
            self._pending_writes.clear()
            self.rejections += 1
            self._check_answered_writes()
            return False
        self._check_answered_writes()
        return True

    def row_acknowledged(self, values: Sequence[str]) -> bool:
        """True when the last write is confirmed by new evidence for this row.

        A write request sent after the last committing click began was
        answered 2xx with no error in its body, and a line read after the
        click that was not on screen before it names this row. A chart
        header that already showed the name proves nothing, also when it is
        read again in the same container as a new, unrelated banner.
        """
        if self.writes_confirmed < 1:
            return False
        return any(
            _phrase_shown(text, v)
            for text in self.fresh_reads_since_commit
            for v in values
            if len(re.findall(r"\w", str(v))) >= 2
        )

    def _screen_raw(self) -> str:
        return str(
            self.page.evaluate("() => document.body ? document.body.innerText : ''")
        )

    def _note_pre_commit_screen(self, raw: str) -> None:
        self._pre_commit_screen = " ".join(raw.split()).casefold()
        self._pre_commit_lines = {
            " ".join(cell.split()).casefold()
            for line in raw.splitlines()
            for cell in _cells(line)
        }
        self._pre_commit_reads = dict(self._last_reads)

    def _note_read(self, value: Any, anchor_id: str) -> Any:
        if isinstance(value, str):
            # Text tables are judged cell by cell too: columns are split on
            # tabs and runs of spaces.
            raw_lines = [cell for line in value.splitlines() for cell in _cells(line)]
        elif isinstance(value, list):
            # A table read cell by cell: an unchanged row ID cell beside a
            # changed status cell is no new evidence that names the row.
            raw_lines = [
                str(cell)
                for row in value
                if isinstance(row, Mapping)
                for cell in row.values()
            ]
        else:
            raw_lines = [canonical_json(value)]
        lines = [" ".join(line.split()) for line in raw_lines]
        lines = [line for line in lines if line]
        self.reads_since_commit.append(" ".join(lines))
        before = {line.casefold() for line in self._pre_commit_reads.get(anchor_id, [])}
        for line in lines:
            low = line.casefold()
            # The delta: a whole line that was neither on screen nor in this
            # control before the click, and is no piece of what was shown.
            if (
                low not in before
                and low not in self._pre_commit_lines
                and low not in self._pre_commit_screen
            ):
                self.fresh_reads_since_commit.append(line)
        self._last_reads[anchor_id] = lines
        return value

    # -- origin ---------------------------------------------------------------
    def on_origin(self) -> bool:
        """True when an origin is pinned and the page is on it."""
        return self.bound_origin is not None and (
            _origin_of(self.page.url) == self.bound_origin
        )

    def require_origin(self) -> None:
        """Halt unless the page is on the pinned authorized origin."""
        if self.bound_origin is None:
            raise Escalation("ORIGIN_NOT_PINNED", "open the app with goto first")
        if _origin_of(self.page.url) != self.bound_origin:
            raise Escalation("CROSS_ORIGIN", "the page left the authorized origin")

    def _rest_at(self, point: tuple[float, float], aimed: Aimed) -> None:
        """The pointer rests at ``point``, aimed at ``aimed``: the aim held
        before it is let go."""
        if self.pointer_hit is not aimed:
            _let_go_aim(self.pointer_hit)
        self.pointer_at, self.pointer_hit = point, aimed

    def _pointer_moved(self) -> None:
        """The pointer may have moved off where a pager left it: nothing is
        pressed there, and the aim held for it is let go, as is the hit held
        for a press (:meth:`_hold_hit`)."""
        _let_go_aim(self.pointer_hit)
        self.pointer_at, self.pointer_hit = None, None
        self._held = False
        self._dom_rest()

    def _still_home(self, left_before: int) -> None:
        """Halt if the page left the authorized origin since ``left_before``."""
        if self._left_origin != left_before:
            raise Escalation("CROSS_ORIGIN", "the page left during the action")
        self.require_origin()

    def _bind(self, handle: Any, left_before: int) -> Any:
        """``handle`` when its own document is on the authorized origin."""
        from playwright.sync_api import Error as PlaywrightError

        self._still_home(left_before)
        try:
            url = handle.evaluate("el => el.ownerDocument.URL")
        except PlaywrightError:
            self._still_home(left_before)
            raise Escalation(
                "STALE_PAGE", "the page changed under the control"
            ) from None
        if _origin_of(str(url)) != self.bound_origin:
            raise Escalation("CROSS_ORIGIN", "the control is on another origin")
        return handle

    def _handle(self, anchor_id: str, *, wait: bool = True) -> Any:
        """The anchor's element in the current document, origin-checked.

        ``wait`` waits up to ``timeout_ms`` for it to be attached; otherwise
        None when it is not on the page now.
        """
        from playwright.sync_api import Error as PlaywrightError

        selector = self.catalog.spec(anchor_id).selector
        _refuse_unported(selector)
        self.require_origin()
        left = self._left_origin
        try:
            if wait:
                handle = self.page.wait_for_selector(
                    selector, state="attached", timeout=self.timeout_ms
                )
            else:
                handle = self.page.query_selector(selector)
        except PlaywrightError:
            self._still_home(left)
            raise
        if handle is None:
            self._still_home(left)
            return None
        try:
            return self._bind(handle, left)
        except BaseException:
            # Refused (another origin, a page gone): never left behind.
            _let_go([handle])
            raise

    def _act(self, anchor_id: str, action: Callable[[Any], Any]) -> Any:
        """Resolve the anchor and run ``action`` on that element only.

        An element the app re-rendered before the action reached it is
        resolved again, in the current document and with the origin checked
        again; nothing was dispatched to the detached one.
        """
        from playwright.sync_api import Error as PlaywrightError

        for attempt in range(3):
            left = self._left_origin
            handle = self._handle(anchor_id)
            self._pointer_moved()
            try:
                return action(self._bind(handle, left))
            except PlaywrightError as exc:
                self._still_home(left)
                if attempt == 2 or "not attached" not in str(exc):
                    raise
            finally:
                # The action is done with it: no handle outlives the step.
                _let_go([handle])
        raise AssertionError("unreachable")

    # -- dialogs ------------------------------------------------------------
    def current_origin(self) -> str:
        """The branch-table origin for the page as it is now.

        The configured ``portal_origin`` only while the page is on the pinned
        authorized origin; anywhere else, the page's real origin, which no
        taught branch carries.
        """
        actual = _origin_of(self.page.url)
        if actual and actual == self.bound_origin:
            return self.interrupts.portal_origin
        return actual or "about:blank"

    def _visible_modal(self) -> Any:
        """The first dialog shown, for the caller to let go of; every other
        one found is let go here."""
        _refuse_unported(self.catalog.modal_selector)
        found = self.page.query_selector_all(self.catalog.modal_selector)
        shown = None
        try:
            for modal in found:
                if modal.is_visible():
                    shown = modal
                    break
        finally:
            _let_go(m for m in found if m is not shown)
        return shown

    def probe_modal(self) -> ModalSnapshot | None:
        """The dialog on screen, None for none: only what of it shows,
        read as drawn (:meth:`_modal_nodes`). What it reads, each node's
        text, place and whether it is an option, is kept as the dialog an
        answer is approved for (:meth:`choose_modal_option`); each probe
        replaces it."""
        # An approval is replaced by each probe, never carried past one.
        self._probed_modal = None
        # A dialog off the authorized origin is never read: CROSS_ORIGIN, not
        # UNSEEN_MODAL, and its text never reaches a card.
        self.require_origin()
        left = self._left_origin
        root = self._visible_modal()
        if root is None:
            self._still_home(left)
            return None
        try:
            root = self._bind(root, left)
            shown, options = self._modal_nodes(root)
        finally:
            _let_go([root])
        _let_go(button for button, _text in options)
        # Each option is its own control, however close its neighbor: a
        # button's box includes its padding, so two buttons 10 px apart
        # would read as one label.
        words = [
            ocr_word(
                text=node.text,
                x=node.x,
                y=node.y,
                width=max(1, node.width),
                height=max(1, node.height),
                interactive=node.option,
            )
            for node in shown
        ]
        self._still_home(left)
        self._probed_modal = _modal_layout(shown)
        return ModalSnapshot(
            words=words,
            options=[text for _button, text in options],
            origin=self.current_origin(),
        )

    def choose_modal_option(self, option: str) -> None:
        """Press ``option`` on the dialog :meth:`probe_modal` just read.

        The dialog on screen must still read as it did then
        (:meth:`_modal_layout`), each node's text, place and part (option
        or prompt) alike: one retitled since ("Save changes?" to "Discard
        changes?") halts ``DIALOG_CHANGED``, and one that changes as the
        pointer comes halts ``STALE_PAGE`` (:meth:`_answer`), nothing
        pressed. The option pressed is the one that renders ``option``
        (its ``::before`` and ``::after`` text included), read in that same
        look: a "Do not " ``::before`` makes another option. With no dialog
        probed, or two options reading ``option``, ``OPTION_MISSING``."""

        approved, self._probed_modal = self._probed_modal, None
        self.require_origin()
        left = self._left_origin
        root = self._visible_modal()
        if root is None:
            raise Escalation("OPTION_MISSING", "the dialog closed")
        options: list[tuple[Any, str]] = []
        try:
            self._choose(root, left, option, approved, options)
        finally:
            _let_go([root, *(button for button, _text in options)])
        self.settle()

    def _choose(
        self,
        root: Any,
        left: int,
        option: str,
        approved: Any,
        options: list[tuple[Any, str]],
    ) -> None:
        """:meth:`choose_modal_option` on dialog ``root``, the options it
        reads put in ``options`` for the caller to let go of."""
        from playwright.sync_api import Error as PlaywrightError

        # An approved answer is for the dialog as taught: not for one that
        # now carries an error, nor while an error shows behind it.
        if self.error_banner_visible(in_modal=True):
            self.rejections += 1
            raise Escalation("ERROR_BANNER", "an error message is on screen")
        if approved is None:
            raise Escalation("OPTION_MISSING", "no approved dialog to answer")
        # The dialog as probed for the answer (its prompt, title and
        # options, only what shows, where it is drawn): one that turned
        # "Discard changes?" since, or turns it as the pointer comes, is
        # another dialog.
        shown, read = self._modal_nodes(root)
        options.extend(read)
        if _modal_layout(shown) != approved:
            raise Escalation("DIALOG_CHANGED", "the dialog is not the approved one")
        matches = [button for button, text in options if text == option]
        if len(matches) > 1:
            raise Escalation("OPTION_MISSING", "two options read as the approved one")
        if not matches:
            raise Escalation("OPTION_MISSING", "approved option not on screen")
        # The answer's click takes the pointer away from any control a pager
        # left it on.
        self._pointer_moved()
        try:
            self._answer(self._bind(matches[0], left), option, root, approved)
        except PlaywrightError:
            self._still_home(left)
            raise

    def _modal_nodes(self, root: Any) -> tuple[list[_ModalNode], list[tuple[Any, str]]]:
        """Dialog ``root``'s prompt, title and option nodes that show, as
        :data:`_MODAL_READ_JS` reads them (text spacing collapsed and case
        kept, box, option or not, where each text of it is drawn), and its
        option nodes that show, each with the text it renders: all read in
        one task. A ``hidden`` "Discard changes?" beside "Save changes?" is
        no part of it, so the two trading places is another dialog; a
        ``display: contents`` warning is. ``STALE_PAGE`` for text that
        cannot be read. The caller lets go of the option elements returned;
        every other handle the read takes is let go here."""
        for selector in (
            self.catalog.modal_text_selector,
            self.catalog.modal_option_selector,
        ):
            _refuse_unported(selector)
        nodes = root.query_selector_all(
            f"{self.catalog.modal_text_selector}, {self.catalog.modal_option_selector}"
        )
        try:
            options = root.query_selector_all(self.catalog.modal_option_selector)
        except BaseException:
            _let_go(nodes)
            raise
        try:
            self._mark_closed_hidden()
            got = self.page.evaluate(_MODAL_READ_JS, [nodes, options, root])
        except BaseException:
            _let_go(options)
            raise
        finally:
            _let_go(nodes)
        if got == _UNREADABLE:
            _let_go(options)
            raise Escalation("STALE_PAGE", "the dialog shows text that cannot be read")
        shown = []
        for read in got[0]:
            if read is None:
                continue
            text, x, y, width, height, option, pieces, place = read
            text = " ".join(str(text or "").split())
            if text:
                shown.append(
                    _ModalNode(
                        text,
                        round(x),
                        round(y),
                        round(width),
                        round(height),
                        bool(option),
                        tuple((str(t), int(px), int(py)) for t, px, py in pieces),
                        (int(place[0]), int(place[1])),
                    )
                )
        shown = _reading_order(shown)
        read = list(zip(options, (" ".join(str(t or "").split()) for t in got[1])))
        _let_go(el for el, text in read if not text)
        return shown, [(el, text) for el, text in read if text]

    def _answer(
        self,
        button: Any,
        option: str,
        root: Any = None,
        prompt: list[Any] | None = None,
    ) -> None:
        """Press dialog ``button``, labelled ``option``, as any control is
        pressed: the pointer brought to a point checked before it comes
        (:meth:`_lock_on`), the screen let settle, and the button pressed
        there in place (:meth:`_press_here`) only while it still renders
        ``option``, dialog ``root`` still on the page reads ``prompt``
        (:func:`_modal_layout`), and no error shows: an option renamed as
        the pointer came ("Continue" to "Dismiss"), a dialog retitled ("Save
        changes?" to "Discard changes?"), its words drawn in another order,
        or an option turned prompt text, halts ``STALE_PAGE``, nothing
        pressed."""
        if not button.evaluate(_FRAMES_SHOWN_JS):
            raise Escalation("STALE_PAGE", "the frame the control is in is hidden")
        self._wait_ready(button)
        button.scroll_into_view_if_needed(timeout=self.timeout_ms)
        at = self._aim(button)
        try:
            self._answer_at(button, option, root, prompt, self._lock_on(button, at))
        finally:
            _let_go_aim(at)

    def _answer_at(
        self, button: Any, option: str, root: Any, prompt: Any, aimed: Aimed
    ) -> None:
        """:meth:`_answer` once the point on ``button`` is locked on."""
        if not aimed[2].evaluate(_HIT_PRESSABLE_JS, button):
            raise Escalation("STALE_PAGE", "the control does not take a press")
        with self._gone_is_stale():
            self.page.mouse.move(aimed[4], aimed[5])
            self.settle()
            self._mark_closed_hidden()
            # Read as the dialog's options are (:data:`_MODAL_READ_JS`), as
            # drawn: the label matched is the label pressed.
            got = self.page.evaluate(_MODAL_READ_JS, [[], [button], None])
            label = _UNREADABLE if got == _UNREADABLE else got[1][0]
            if label in (_UNREADABLE, None) or " ".join(str(label).split()) != option:
                raise Escalation(
                    "STALE_PAGE", "the dialog option changed as the pointer came"
                )
            if root is not None and not root.evaluate("e => e.isConnected"):
                raise Escalation("STALE_PAGE", "the dialog changed as the pointer came")
            if root is not None:
                shown, options = self._modal_nodes(root)
                _let_go(button for button, _text in options)
                if _modal_layout(shown) != prompt:
                    raise Escalation(
                        "STALE_PAGE", "the dialog changed as the pointer came"
                    )
            if self.error_banner_visible(in_modal=True):
                self.rejections += 1
                raise Escalation("ERROR_BANNER", "an error message is on screen")
            self._press_here(button, aimed, False, controls=False)

    def settle(self) -> None:
        """Wait for the screen to settle after an action.

        A click on a link or a form button can start a full page load. Wait
        for the new document first, and start over if the load replaces the
        page while it is being watched.
        """
        from playwright.sync_api import Error as PlaywrightError

        for attempt in range(3):
            try:
                self.page.wait_for_load_state(
                    "domcontentloaded", timeout=self.timeout_ms
                )
                self.page.evaluate(_SETTLE_JS, [self.quiet_ms, 5000])
                return
            except PlaywrightError as exc:
                if attempt == 2 or "context was destroyed" not in str(exc):
                    raise

    def clear_interrupts(self) -> int:
        return clear_interrupts(
            probe=self.probe_modal,
            choose=self.choose_modal_option,
            state=self.interrupts,
        )

    def error_banner_visible(self, *, in_modal: bool = False) -> bool:
        anchors = [s.selector for s in self.catalog.anchors.values()]
        return bool(
            self.page.evaluate(
                _ERROR_BANNER_JS,
                [
                    self.catalog.error_selector,
                    self.catalog.modal_selector,
                    anchors,
                    in_modal,
                ],
            )
        )

    def _halt_if_refused(self, rejections_before: int) -> None:
        if self.error_banner_visible():
            self.rejections += 1
            raise Escalation("ERROR_BANNER", "an error message is on screen")
        if self.rejections > rejections_before:
            raise Escalation("WRITE_REJECTED", "the server refused a write")

    def _step(
        self,
        action: Callable[[], Any],
        *,
        settle: bool = False,
        anchor_id: str | None = None,
        check: Callable[[], Any] | None = None,
        count_at_press: bool = False,
    ) -> Any:
        """Run one UI step between dialog checks.

        ``check`` runs once the dialogs before the step are answered, after
        ``before_commit`` and just before any write is counted: one that
        halts (the control disabled meanwhile) leaves ``commits_sent`` as
        it was. With ``count_at_press`` the write is counted by ``action``
        itself (:meth:`_count_commit`), after its own last check and just
        before the press: a control disabled between the two checks halts
        with nothing counted.
        """

        def run() -> Any:
            # Act only on the authorized origin, on a screen with no error.
            self.require_origin()
            self._halt_if_refused(self.rejections)
            commits = anchor_id is not None and self.catalog.spec(anchor_id).commits
            if commits:
                # What the screen showed before the write, so a confirmation
                # must be something new.
                self._note_pre_commit_screen(self._screen_raw())
                if self.before_commit is not None:
                    self.before_commit()
            if check is not None:
                check()
            sent = self.commits_sent
            self._commit_pending = commits
            try:
                if not count_at_press:
                    self._count_commit()
                result = action()
            finally:
                self._commit_pending = False
            if settle:
                self.settle()
            if self.commits_sent > sent:
                self.settle_writes()
            return result

        # Before any dialog is probed, not just before the action.
        self.require_origin()
        before = self.rejections
        result = step_with_interrupts(
            run,
            probe=self.probe_modal,
            choose=self.choose_modal_option,
            state=self.interrupts,
        )
        self._halt_if_refused(before)
        return result

    def _count_commit(self) -> None:
        """Count the committing step's write as sent (once; nothing for a
        step that commits nothing)."""
        if not self._commit_pending:
            return
        self._commit_pending = False
        self.commits_sent += 1
        self.reads_since_commit.clear()
        self.fresh_reads_since_commit.clear()
        # Requests sent while the control is looked up or hovered are not
        # the click's: the watch starts in ``_click_now``.
        self._arm_commit_watch()
        self._watch_writes = False

    def _arm_commit_watch(self) -> None:
        """From here on, write requests belong to the committing click."""
        self.writes_confirmed = 0
        self._answered_writes.clear()
        self._commit_writes.clear()
        self._watch_writes = True

    def _aim(
        self, handle: Any, skip: int = 0, controls: bool = True
    ) -> tuple[float, float, Any, Any]:
        """Where to press ``handle`` (:data:`_AIM_JS`), the element hit
        there and the elements from it up to the control, all in one task,
        before the pointer comes, past the first ``skip`` such points; with
        ``controls``, on no other control inside it. ``STALE_PAGE`` for a
        control with no point of its own in view."""
        found = handle.evaluate_handle(_AIM_JS, [int(skip), bool(controls)])
        made: list[Any] = []
        kept: list[Any] = []
        try:
            x, y = found.evaluate("f => [f[0], f[1]]")
            made.append(found.get_property("2"))
            hit = made[-1].as_element()
            if x is None or hit is None:
                raise Escalation("STALE_PAGE", "the control is covered")
            kept = [hit, found.get_property("3")]
            return float(x), float(y), kept[0], kept[1]
        finally:
            # Only the element hit and the chain are the caller's to let go
            # of (:func:`_let_go_aim`).
            _let_go([found, *(h for h in made if h not in kept)])

    def _lock_on(
        self, handle: Any, at: tuple[float, float, Any, Any], controls: bool = False
    ) -> Aimed:
        """``at`` (``(x, y, hit, chain)`` in the control's own document, a
        frame's for one in a frame, ``chain`` the elements from ``hit`` up
        to the control or its list row, found with the point in one task),
        with where the point is on the page and each frame's own move on the
        way, through every frame around it (:data:`_TO_TOP_JS`), as ``(x, y,
        hit, chain, px, py, offsets, node)``, ``node`` the element DevTools
        hits there (:meth:`_node_at`), before the pointer comes;
        ``STALE_PAGE`` when a frame around it is covered there, clipped
        away, transformed, faded, inert or from another origin, or the
        control does not paint (:data:`_PAINTED_JS`): a control hidden
        before the pointer comes is never hovered, whatever its hover would
        show. With ``controls`` (a row passing over the controls in it), a
        disabled control inside a closed shadow root is locked on, for the
        caller to pass over; without, it halts as any disabled box does."""
        x, y, hit, chain = at
        # Nothing is held from here to the press: the hit is held once the
        # pointer rests on it (_press_here), and DevTools rests as the
        # pointer comes (_dom_rest).
        self._held = False
        try:
            if not handle.evaluate(_PAINTED_JS):
                raise Escalation("STALE_PAGE", "the control is hidden")
            top = handle.evaluate(_TO_TOP_JS, [x, y])
            if top is None:
                raise Escalation("STALE_PAGE", "the frame the control is in is covered")
            node = self._node_at(handle, x, y, float(top[0]), float(top[1]), top[2])
            if node is None or (
                not controls and isinstance(node, tuple) and node[3] is False
            ):
                raise Escalation(
                    "STALE_PAGE",
                    "the control renders in a box that is disabled, hidden, turned"
                    " or faded",
                )
        finally:
            self._dom_rest()
        return x, y, hit, chain, float(top[0]), float(top[1]), top[2], node

    def _hold_hit(self, node: Any, x: float, y: float) -> bool:
        """Hold what DevTools hit (``node``, :data:`FlatHit`) at ``(x,
        y)`` in its document, when it is inside a closed shadow root, for the
        last look before the press (:data:`_HOLD_HIT_JS`): the page's scripts
        hit only its host there, so a button put in its place, or one whose
        "Open" turns "Preview" in place, a moment before the press, would
        be pressed. Only the closed roots around the hit and in its control
        are read (:func:`_closed_roots_held`), never one beside them; the
        nodes up from the hit and what Chromium names the control are held
        with the hit itself (:func:`_hit_held`). Whether one is held;
        ``STALE_PAGE`` where DevTools does not answer."""
        from playwright.sync_api import Error as PlaywrightError

        devtools = self._devtools()
        if devtools is None or not isinstance(node, tuple):
            return False
        try:
            with _object_group(devtools, "openadapt-hold") as group:
                root = devtools.send("DOM.getDocument", {"depth": -1, "pierce": True})[
                    "root"
                ]
                # A hit on ::before/::after text is held as the element it
                # renders in: Chromium 159 resolves a pseudo-element to a
                # CSSPseudoElement, no node at all, where earlier ones gave
                # an element under it.
                found = devtools.send(
                    "DOM.resolveNode",
                    {
                        "backendNodeId": _pseudo_owner(root, node[0]),
                        "objectGroup": group,
                    },
                )
                # The closed shadow roots around the hit (the walk up from it
                # crosses the slot a node renders in inside one) and in the
                # control it is in (its label), never one beside them: a
                # click beside 512 empty closed hosts resolves none of them.
                # One attached after this is a root pushed, which halts the
                # press (_press_here); one attached while detached and put
                # in place of a box around the hit is another chain
                # (_hit_held).
                sent = self._roots_pushed
                roots = [
                    devtools.send(
                        "DOM.resolveNode", {"backendNodeId": key, "objectGroup": group}
                    )["object"]["objectId"]
                    for key in _closed_roots_held(root, node[0])
                ]
                held = devtools.send(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": found["object"]["objectId"],
                        "functionDeclaration": _HOLD_HIT_JS,
                        "arguments": [{"value": x}, {"value": y}]
                        + [{"objectId": r} for r in roots],
                        "returnByValue": True,
                    },
                )["result"]["value"]
        except (PlaywrightError, KeyError, TypeError):
            raise Escalation(
                "STALE_PAGE", "the element hit in a closed shadow root cannot be held"
            ) from None
        self._held_roots = sent
        return bool(held)

    def _node_at(
        self,
        handle: Any,
        x: float,
        y: float,
        px: float,
        py: float,
        offsets: list[list[float]],
    ) -> Any:
        """What DevTools hits at ``(px, py)`` on the page (:data:`FlatHit`),
        for ``handle`` pressed at ``(x, y)`` in its own document, when it and
        everything it renders in takes a press and shows: through the
        frames around it (:meth:`_frames_true`) or in the page's own
        document (:meth:`_flat_clear`); None when not. The press checks the
        same is hit there once the pointer rests on it: one put in its
        place inside a closed shadow root is another, as is one whose text
        changed in place."""
        if offsets:
            return self._frames_true(handle, x, y, px, py)
        return self._flat_clear(px, py)

    def _flat_clear(self, px: float, py: float) -> Any:
        """For a control in the page's own document, pressed at ``(px,
        py)``: the element hit there when it and every one it renders in
        takes a press and shows as Chromium has them (:func:`_flat_tree_node`),
        through a slot in a closed shadow root the page's scripts cannot
        see; None when not. :data:`_NO_DEVTOOLS` where the browser has no
        DevTools: the scripts' own walks still ran."""
        devtools = self._devtools()
        if devtools is None:
            return _NO_DEVTOOLS
        return _flat_tree_node(devtools, px, py)

    @contextlib.contextmanager
    def _gone_is_stale(self) -> Iterator[None]:
        """``STALE_PAGE`` in place of the browser's error when the control's
        frame or document goes away as the pointer comes or rests on it (a
        hover that removes the frame); ``CROSS_ORIGIN`` when the page left."""
        from playwright.sync_api import Error as PlaywrightError

        left = self._left_origin
        try:
            yield
        except PlaywrightError as exc:
            if not any(m in str(exc) for m in _GONE_ERRORS):
                raise
            self._still_home(left)
            raise Escalation(
                "STALE_PAGE", "the control's document went away under the pointer"
            ) from None

    def _devtools(self) -> Any:
        """A DevTools session on the page, None where the browser has none.

        Held per page and reused by every check: one on a page left behind
        is detached when the page changes."""
        from playwright.sync_api import Error as PlaywrightError

        session, page = self._devtools_on
        if page is not self.page:
            # One session per page, reused by every check on it: the one on
            # a page left behind is detached first.
            if session is not None:
                with contextlib.suppress(PlaywrightError):
                    session.detach()
            try:
                session = self.page.context.new_cdp_session(self.page)
            except (PlaywrightError, AttributeError):
                session = None
            self._roots_pushed += 1
            if session is not None:
                # A shadow root attached to an element DevTools already
                # sent (every one, after DOM.getDocument), closed or not:
                # a root the page's scripts never see, through whose slot
                # a form's formdata event may now pass.
                for event in (
                    "DOM.shadowRootPushed",
                    "DOM.shadowRootPopped",
                    "DOM.documentUpdated",
                ):
                    session.on(event, self._root_pushed)
            self._devtools_on = (session, self.page)
            if session is not None:
                page_on = self.page

                def crashed(_page: Any = None) -> None:
                    self._crashed = page_on

                with contextlib.suppress(PlaywrightError, AttributeError):
                    page_on.on("crash", crashed)
        # Any question to it may have DevTools watch the DOM until it rests.
        self._dom_armed = session is not None
        return session

    def _root_pushed(self, _event: Any = None) -> None:
        self._roots_pushed += 1

    def _dom_rest(self) -> None:
        """Let DevTools stop watching the page's DOM (``DOM.disable``) after
        reads, unless a hit is held for a press (:meth:`_hold_hit`), whose
        roots are counted up to the last look before it (:meth:`_press_here`
        rests right after, before the button goes down): Chromium 159's
        renderer crashes when a page puts its first ``<slot>`` in a shadow
        root while the DOM domain a pierced ``DOM.getDocument`` turned on
        watches it, so no pointer move, press or scroll is ever sent with
        it watching. A root attached while it rests is never pushed, so the
        count moves on here (:meth:`_root_pushed`): closed roots found
        before are found again before a read relies on them
        (:meth:`_heard_fresh`), the next ``DOM.getDocument`` watching the
        page again. Nothing when it rests already, and nothing is sent to
        a page closed or crashed, which would never answer."""
        from playwright.sync_api import Error as PlaywrightError

        session, page = self._devtools_on
        if not self._dom_armed or session is None or self._held:
            return
        self._dom_armed = False
        if page is not self.page:
            return
        if self._crashed is not page and not page.is_closed():
            with contextlib.suppress(PlaywrightError):
                session.send("DOM.disable")
        self._root_pushed()

    def _roots_unmoved(self) -> bool:
        """Whether no shadow root was pushed since :meth:`_mark_formdata_heard`
        last found the closed ones, every event DevTools sent before a
        question to it in (``STALE_PAGE`` where it does not answer)."""
        from playwright.sync_api import Error as PlaywrightError

        devtools = self._devtools()
        if devtools is None:
            return False
        try:
            devtools.send("Runtime.evaluate", {"expression": "0"})
        except PlaywrightError:
            raise Escalation(
                "STALE_PAGE", "the page's form listeners could not be read"
            ) from None
        return self._roots_pushed == self._roots_marked

    def _roots_now(self, whole: bool = False) -> int | None:
        """How many shadow roots DevTools has pushed (:meth:`_root_pushed`),
        every event it sent before this answer in; with ``whole``, the
        whole document (closed roots and all) sent to it first, so a root
        attached to any element on the page from here on is pushed. None
        where the browser has no DevTools; ``STALE_PAGE`` where it does
        but does not answer, or, with ``whole``, where a root is pushed
        once the document is sent (one attached right after it), which is
        never taken into the count."""
        from playwright.sync_api import Error as PlaywrightError

        devtools = self._devtools()
        if devtools is None:
            return None
        try:
            if whole:
                devtools.send("DOM.getDocument", {"depth": -1, "pierce": True})
            sent = self._roots_pushed
            devtools.send("Runtime.evaluate", {"expression": "0"})
        except PlaywrightError:
            raise Escalation(
                "STALE_PAGE", "the page's shadow roots could not be read"
            ) from None
        if whole and self._roots_pushed != sent:
            raise Escalation(
                "STALE_PAGE", "a shadow root was attached as the page was read"
            )
        return self._roots_pushed

    def _heard_fresh(self, heard: bool | None) -> bool | None:
        """``heard`` (:meth:`_mark_formdata_heard`'s answer, None when not
        asked), marked again first when a shadow root was pushed since the
        mark (:meth:`_roots_unmoved`): a closed root attached since to an
        element already on the page, which the page's scripts never see,
        its slot hearing formdata, is found before any payload is built."""
        if heard is not True or self._roots_unmoved():
            return heard
        return self._mark_formdata_heard()

    def _heard_held(self, heard: bool | None) -> None:
        """After a look read with ``heard`` true: ``STALE_PAGE`` when a
        shadow root was pushed while it read, its check of the page's
        formdata listeners possibly blind to it."""
        if heard is True and not self._roots_unmoved():
            raise Escalation(
                "STALE_PAGE", "the page's shadow roots changed as its forms were read"
            )

    def _mark_closed_hidden(self) -> None:
        """Mark, for the next read (:data:`_LOOK_JS`'s ``closedHidden``),
        every node, element or text, slotted into a closed shadow root's
        hidden box (:data:`_CLOSED_SLOT_HIDDEN_JS`): a bare "Draft" in a
        host whose closed root wraps its slot at opacity 0 renders in no box
        the page's scripts can see, and would read as shown. What is slotted
        into a box under a ``url()`` filter, which may hide or show it, is
        marked so a read of it halts (``closedUnknown``), and what the boxes
        around each slot do to every other node in it is kept for the reader
        (``closedClips``). The marks of the read before are cleared first. Nothing where the browser has no
        DevTools; ``STALE_PAGE`` where it does but does not answer."""
        from playwright.sync_api import Error as PlaywrightError

        devtools = self._devtools()
        if devtools is None:
            return
        unanswered = (PlaywrightError, KeyError, TypeError)
        try:
            devtools.send(
                "Runtime.evaluate",
                {
                    "expression": "".join(
                        f"document[Symbol.for({json.dumps(k)})] = new WeakSet(), "
                        for k in (_CLOSED_HIDDEN_KEY, _CLOSED_UNKNOWN_KEY)
                    )
                    + f"document[Symbol.for({json.dumps(_CLOSED_CLIP_KEY)})]"
                    " = new WeakMap(), 0"
                },
            )
            root = devtools.send("DOM.getDocument", {"depth": -1, "pierce": True})[
                "root"
            ]
            slots: list[int] = []
            stack: list[tuple[Any, bool]] = [(root, False)]
            while stack:
                node, closed = stack.pop()
                if closed and node.get("localName") == "slot":
                    slots.append(node["backendNodeId"])
                for shadow in node.get("shadowRoots", []):
                    stack.append(
                        (shadow, closed or shadow.get("shadowRootType") == "closed")
                    )
                stack.extend((child, closed) for child in node.get("children", []))
            for key in slots:
                with _object_group(devtools, "openadapt-closed-hidden") as group:
                    found = devtools.send(
                        "DOM.resolveNode", {"backendNodeId": key, "objectGroup": group}
                    )
                    devtools.send(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": found["object"]["objectId"],
                            "functionDeclaration": _CLOSED_SLOT_HIDDEN_JS,
                            "returnByValue": True,
                        },
                    )
        except unanswered:
            raise Escalation(
                "STALE_PAGE", "the page's closed shadow roots could not be read"
            ) from None
        finally:
            self._dom_rest()

    def _mark_formdata_heard(self) -> bool:
        """Set up, for the next look at a list's forms (:data:`_ROWS_JS`'s
        ``heard``), whether page code may hear a form's ``formdata`` event
        (:data:`_FORMDATA_HEARS_JS`): code that may change what a form
        sends at the press, which a look never runs. The look asks it of
        each form in the very task that would build its payload, by
        DevTools' own ``getEventListeners`` (a listener or an
        ``onformdata`` handler on the window, the form or any node on the
        path its event takes up, through slots in closed shadow roots, as
        DevTools finds those roots now): a listener added after this, on
        the form or above it, is heard all the same. A form whose path
        holds an element that was not on the page when this ran (a clone
        put in a form's place, a host added) is heard. False where the
        browser has no DevTools (every form then counts as heard);
        ``STALE_PAGE`` where it does but does not answer."""
        from playwright.sync_api import Error as PlaywrightError

        devtools = self._devtools()
        if devtools is None:
            return False
        # The console's getEventListeners, and every element on the page
        # (open shadow roots too), taken before DevTools finds the closed
        # roots: an element put in after, and the closed root it may hold,
        # is no element seen.
        kit = (
            "(() => {"
            + _UP_JS
            + """
  const seen = new WeakSet(), roots = [document];
  for (let i = 0; i < roots.length; i++) {
    for (const e of roots[i].querySelectorAll('*')) {
      seen.add(e);
      const root = domShadowRoot(e);
      if (root) roots.push(root);
    }
  }
  return [getEventListeners, seen];
})()"""
        )
        try:
            with _object_group(devtools, "openadapt-formdata") as group:
                found = devtools.send(
                    "Runtime.evaluate",
                    {
                        "expression": kit,
                        "includeCommandLineAPI": True,
                        "objectGroup": group,
                    },
                )
                if "exceptionDetails" in found:
                    raise KeyError("getEventListeners")
                # Every closed shadow root in the page's own document (a
                # frame's forms are never a list's), each as an object the
                # page's scripts are never given.
                root = devtools.send("DOM.getDocument", {"depth": -1, "pierce": True})[
                    "root"
                ]
                # The closed roots found here are stale once DevTools pushes
                # another after this answer (_heard_fresh).
                self._roots_marked = self._roots_pushed
                closed: list[int] = []
                stack = [root]
                while stack:
                    node = stack.pop()
                    for shadow in node.get("shadowRoots", []):
                        if shadow.get("shadowRootType") == "closed":
                            closed.append(shadow["backendNodeId"])
                        stack.append(shadow)
                    stack.extend(node.get("children", []))
                roots = [
                    devtools.send(
                        "DOM.resolveNode", {"backendNodeId": key, "objectGroup": group}
                    )["object"]["objectId"]
                    for key in closed
                ]
                made = devtools.send(
                    "Runtime.callFunctionOn",
                    {
                        "objectId": found["result"]["objectId"],
                        "functionDeclaration": _FORMDATA_HEARS_JS,
                        "arguments": [{"objectId": r} for r in roots],
                        "objectGroup": group,
                    },
                )
                if "exceptionDetails" in made:
                    raise KeyError("formdata")
        except (PlaywrightError, KeyError, TypeError):
            raise Escalation(
                "STALE_PAGE", "the page's form listeners could not be read"
            ) from None
        return True

    def _form_payloads(self, count: int) -> list[Any]:
        """The payloads of the ``count`` forms the look at a list left to be
        built apart (:data:`_FORM_PAYLOADS_JS`), in order: built through
        DevTools in a task of their own, right after DevTools has sent every
        shadow root pushed (:meth:`_heard_fresh`), so a closed root attached
        since the listeners were read, its slot hearing formdata, is found
        before any payload is built, and ``STALE_PAGE`` when one was pushed
        as they were built (:meth:`_heard_held`) or one cannot be read.
        :data:`_OPAQUE` for each where the browser has no DevTools."""
        from playwright.sync_api import Error as PlaywrightError

        devtools = self._devtools()
        if devtools is None:
            return [_OPAQUE] * count
        heard = self._heard_fresh(True)
        try:
            got = devtools.send(
                "Runtime.evaluate",
                {
                    "expression": _FORM_PAYLOADS_JS,
                    "awaitPromise": True,
                    "returnByValue": True,
                },
            )["result"].get("value")
        except (PlaywrightError, KeyError, TypeError):
            got = None
        self._heard_held(heard)
        if not isinstance(got, list) or len(got) != count:
            raise Escalation("STALE_PAGE", "the list's forms cannot be read")
        return got

    def _frames_true(
        self, handle: Any, x: float, y: float, px: float, py: float
    ) -> Any:
        """For ``handle`` in a frame, pressed at ``(x, y)`` in its document,
        ``(px, py)`` on the page: whether the browser shows it where the
        frames' boxes put it (its box on the page, through every transform
        around it, a closed shadow root's too, is its box in its document
        moved by the frames), and the element hit there and every one it
        renders in takes a press and shows (:func:`_flat_tree_node`): the
        element hit there, None when not. A frame in a box the page's
        scripts cannot reach, reflected, faded or aria-disabled, is not."""
        box = handle.bounding_box()
        if box is None:
            return None
        left, top, width, height = handle.evaluate(_RECT_JS)
        laid_out = (left + px - x, top + py - y, width, height)
        shown = (box["x"], box["y"], box["width"], box["height"])
        if any(abs(a - b) > 1 for a, b in zip(laid_out, shown)):
            return None
        devtools = self._devtools()
        return None if devtools is None else _flat_tree_node(devtools, px, py)

    def _click_now(
        self,
        handle: Any,
        anchor_id: str,
        at: tuple[float, float, Any, Any] | None = None,
        row: Any = None,
        recheck: Callable[[], None] | None = None,
        header: tuple[str, Callable[[list[str]], None]] | None = None,
        identity: str | None = None,
    ) -> Any:
        """Click ``handle``, hovered first, committing or not.

        The pointer is brought once to a point on the control where it is
        hit, as the page was before the pointer came (``at``, as ``(x, y,
        hit, chain)``, a point on a list row's text, in list ``row``, when
        given),
        and the control is pressed there, without moving it again: the
        element hit there must still be the one hit before (no label or
        Preview button come up over it or into it), the control must still
        be on the page (in ``row``), show (at an opacity above 0) and take a
        press, or this halts (``STALE_PAGE``) with nothing pressed. One that
        disabled, faded, moved or put another element under the pointer as
        it came is never followed, pressed or counted as written. A
        committing control's write is counted, and watched, from the press
        itself: a write the app sends on lookup or hover never confirms the
        click. ``recheck``, when given, is called with the pointer already
        there, before what is under the pointer is checked: it halts when
        what the pointer's arrival changed (a list row's link, another row)
        is not the page the press was meant for. ``header``, when given, is
        a list's identity header selector and its check: the header is read
        in the last look before the button goes down, in the same task as
        the control and the point (:data:`_LAST_LOOK_JS`), and the check
        called with the text of each of its shown matches (``WRONG_RECORD``
        for another record): a hover that turns it, or puts a button over
        the control, a moment later, while the rest is checked, presses
        nothing. ``identity``, when given, is what list ``row`` is
        (:func:`_row_identity`), read again in that same last look: a row
        whose link turns ``#1`` to ``#2``, or whose form's record turns,
        while the rest is checked, is pressed nothing (``STALE_PAGE``).
        """
        self._pointer_moved()
        # A table row is pressed on no other control in it (:data:`_AIM_JS`),
        # one inside a closed shadow root too, as DevTools hits it: a point
        # on one is passed for the next. A control is pressed on whatever of
        # it is hit (a span wrapping its own button); a point given (a list
        # row's) was chosen by its own rule.
        controls = at is None and row is not None
        if at is None:
            # A frame around it not rendered never shows it: no wait.
            if not handle.evaluate(_FRAMES_SHOWN_JS):
                raise Escalation("STALE_PAGE", "the frame the control is in is hidden")
            # Shown, still and in view, the pointer not yet on it: a trial
            # hover would move it there.
            self._wait_ready(handle)
            handle.scroll_into_view_if_needed(timeout=self.timeout_ms)
            skip = 0
            while True:
                mine = self._aim(handle, skip, controls)
                try:
                    aimed = self._lock_on(handle, mine, controls)
                    if not controls or not _closed_control(aimed[7]):
                        break
                except BaseException:
                    _let_go_aim(mine)
                    raise
                # A point passed over: its handles go with it.
                _let_go_aim(mine)
                skip += 1
            try:
                return self._click_at(
                    handle, anchor_id, aimed, row, controls, recheck, header, identity
                )
            finally:
                # Aimed here, its handles are this click's alone.
                _let_go_aim(mine)
        aimed = self._lock_on(handle, at)
        return self._click_at(
            handle, anchor_id, aimed, row, controls, recheck, header, identity
        )

    def _wait_ready(self, handle: Any) -> None:
        """Wait for ``handle`` to show, take a press and hold still, as
        Playwright waits for a click: taking a press read by the DOM's own
        getters (:data:`_ENABLED_JS`), never Playwright's ``enabled``
        state, whose walk up ``parentElement`` a form's control named
        "parentElement" turns back on itself. Playwright's timeout error
        when it does not."""
        handle.wait_for_element_state("visible", timeout=self.timeout_ms)
        # The handle the wait answers with is let go at once.
        _let_go(
            [
                handle.owner_frame().wait_for_function(
                    _ENABLED_JS, arg=handle, timeout=self.timeout_ms
                )
            ]
        )
        handle.wait_for_element_state("stable", timeout=self.timeout_ms)

    def _click_at(
        self,
        handle: Any,
        anchor_id: str,
        aimed: Aimed,
        row: Any,
        controls: bool,
        recheck: Callable[[], None] | None,
        header: tuple[str, Callable[[list[str]], None]] | None = None,
        identity: str | None = None,
    ) -> Any:
        """:meth:`_click_now` once the point is locked on (``aimed``): it
        halts ``STALE_PAGE`` for a control that does not take the press
        where it was aimed, and whatever ``recheck`` and ``header``'s check
        halt (``WRONG_RECORD`` for a list header turned to another record),
        with nothing pressed."""
        # Disabled before the pointer comes, from the element hit up to the
        # page's root: never hovered, whatever its hover would clear.
        if not aimed[2].evaluate(_HIT_PRESSABLE_JS, row or handle):
            raise Escalation("STALE_PAGE", "the control does not take a press")
        # A list row's text as shown before the pointer comes, case kept: a
        # row whose "aB12" turns "Ab12" on hover is another record.
        text = self._row_text(row) if row is not None else None
        with self._gone_is_stale():
            self.page.mouse.move(aimed[4], aimed[5])
            self._press_here(
                handle,
                aimed,
                self.catalog.spec(anchor_id).commits,
                row,
                text,
                controls,
                recheck,
                header,
                identity,
            )
        return None

    def _row_text(self, row: Any) -> str:
        """List ``row``'s rendered text (:data:`_RENDERED_JS`), spacing
        collapsed and case kept; ``STALE_PAGE`` for text that cannot be
        read."""
        self._mark_closed_hidden()
        text = str(row.evaluate(_RENDERED_JS))
        if text == _UNREADABLE:
            raise Escalation("STALE_PAGE", "the row shows text that cannot be read")
        return " ".join(text.split())

    def _still_aimed(
        self, handle: Any, aimed: Aimed, row: Any = None, controls: bool = True
    ) -> bool:
        """Whether ``handle`` is still as :meth:`_lock_on` found it once
        the pointer rests at ``aimed``: the same element hit there and the
        same elements up from it to the control (in list ``row`` when
        given), the frames around it where they were (:data:`_STILL_HIT_JS`),
        the control still painted (:data:`_PAINTED_JS`), and the same
        element DevTools hits there, in a closed shadow root too, still
        taking a press and shown (:meth:`_node_at`): one put in place of
        the button inside a closed shadow root is another. With
        ``controls``, as :data:`_AIM_JS` aims, the point is on no other
        control inside ``handle`` (a list row's Preview, chosen on purpose
        when nothing else of the row shows, is pressed without it)."""
        x, y, hit, chain, px, py, offsets, node = aimed
        args = [hit, chain, row, x, y, px, py, offsets, controls]
        return bool(
            handle.evaluate(_STILL_HIT_JS, args)
            and handle.evaluate(_PAINTED_JS)
            and self._node_at(handle, x, y, px, py, offsets) == node
        )

    def _press_here(
        self,
        handle: Any,
        aimed: Aimed,
        commits: bool,
        row: Any = None,
        row_text: str | None = None,
        controls: bool = True,
        recheck: Callable[[], None] | None = None,
        header: tuple[str, Callable[[list[str]], None]] | None = None,
        identity: str | None = None,
    ) -> None:
        """Press where the pointer rests on ``handle``, at ``aimed``
        (:meth:`_lock_on`), counting a committing control's write just
        before: the element hit there must still be the one hit before the
        pointer came, the elements from it up to the control (in list
        ``row`` when given) the same ones, the frames around it where they
        were, the same element DevTools hits there (:meth:`_still_aimed`),
        the row's text as it was (``row_text``, case kept), and the control
        still painted (no opacity 0 on it or around it, visible) and take a
        press, as must the element hit and each up from it
        (:data:`_HIT_PRESSABLE_JS`), and ``recheck`` pass, or this halts
        (``STALE_PAGE``) with nothing counted or pressed. ``recheck`` (a
        whole list read again) runs first and what is under the pointer is
        checked after it: a button that comes over the row while the list
        is read takes no press. Last of all, one task reads all of it again
        (:meth:`_last_look`), list ``header`` and the row's ``identity``
        too, then what DevTools hits there once more (the nodes up from the
        hit, the control's name and description: :func:`_hit_held`), nothing
        asked of the browser after it but whether DevTools pushed a shadow
        root as it read: a button put over the control, a header a hover
        turns, a row's link turned, while the rest is checked, a component
        put in place of a box around the hit, or a closed root attached as
        it read, halts (``STALE_PAGE``, ``WRONG_RECORD``)."""
        try:
            hit = aimed[2]
            # Held with the pointer already on it, DevTools watching from
            # here to the last look: what the pointer's arrival changed
            # there is another hit (_still_aimed).
            self._held = self._hold_hit(aimed[7], aimed[0], aimed[1])
            if recheck is not None:
                recheck()
            if row_text is not None and self._row_text(row) != row_text:
                raise Escalation(
                    "STALE_PAGE", "the row's text changed under the pointer"
                )
            # aria-disabled is read up the DOM parents, as Playwright takes it,
            # and up the slot a control renders in (_PRESSABLE_JS).
            if not handle.evaluate(_PRESSABLE_JS) or not hit.evaluate(
                _HIT_PRESSABLE_JS, row or handle
            ):
                raise Escalation("STALE_PAGE", "the control does not take a press")
            # Every root on the page before the point is checked, the whole
            # document sent first: one DevTools pushes from here to the press,
            # right after this read or the last look's, halts (_last_look).
            roots = self._roots_now(whole=True)
            if self._held and roots is not None and roots != self._held_roots:
                # A shadow root attached since the hit was held, its slot
                # perhaps taking the hit into a control the hold never walked.
                raise Escalation(
                    "STALE_PAGE", "a shadow root was attached since the hit was held"
                )
            if not self._still_aimed(handle, aimed, row, controls):
                raise Escalation(
                    "STALE_PAGE", "the control is no longer where the pointer rests"
                )
            self._last_look(
                handle, aimed, row, row_text, controls, header, identity, roots
            )
            # The last look read, DevTools rests before the button goes
            # down: the press may run page code that puts in a <slot>.
            self._held = False
            self._dom_rest()
            if commits:
                self._count_commit()
                self._arm_commit_watch()
            self.page.mouse.down()
            self.page.mouse.up()
        finally:
            # Pressed or halted, the hit is held no longer.
            self._held = False
            self._dom_rest()

    def _last_look(
        self,
        handle: Any,
        aimed: Aimed,
        row: Any,
        row_text: str | None,
        controls: bool,
        header: tuple[str, Callable[[list[str]], None]] | None,
        identity: str | None = None,
        roots: int | None = None,
    ) -> None:
        """The last look before the press, its checks in one task (only
        what each File taken there holds read after, then all of it read
        again, each File the same one; :data:`_LAST_LOOK_JS`): ``handle`` still hit where ``aimed`` (and,
        inside a closed shadow root, the very element DevTools hit there,
        its text as it was: :meth:`_hold_hit`),
        painted and taking a press, ``row``'s text still ``row_text`` (case
        kept) and ``row`` still ``identity`` (:func:`_row_identity`: its
        links, its form and what it sends), else ``STALE_PAGE``; then
        ``header``'s check, given the text of each shown match of its
        selector read in that same task (``STALE_PAGE`` for a header that
        task cannot read). What DevTools hits at the point is read once more
        after the look, the last read before the press (:meth:`_node_at`):
        the same nodes from the hit up the flat tree and the control named
        and described as before (:func:`_hit_held`), else ``STALE_PAGE``. Any
        shadow root DevTools pushed while the look
        read, for any control or row, whatever its form (a closed root
        attached, its slot hearing what the press would send, or taking
        the row), halts ``STALE_PAGE`` too (:meth:`_roots_now`), as does
        any pushed since ``roots``, the count read before the point was
        checked (:meth:`_press_here`): a closed root attached right after
        the whole document was sent is never taken into the count."""
        x, y, hit, chain, px, py, offsets, node = aimed
        aim = [hit, chain, row, x, y, px, py, offsets, controls]
        heard = self._devtools() is not None
        whole = identity is not None
        # Every root on the page before the look: one attached after this
        # (as the formdata listeners are read again, or as the look reads),
        # or since the count before the point was checked, halts before the
        # press; a count read here never stands in for that earlier one.
        now = self._roots_now(whole=True)
        if roots is None:
            roots = now
        elif now != roots:
            raise Escalation(
                "STALE_PAGE", "the page's shadow roots changed as the press was aimed"
            )
        if whole and heard and self._roots_marked >= 0:
            # A closed root attached since the list was read, its slot
            # hearing formdata, is found before the row's payload is built.
            heard = self._heard_fresh(heard) is True
        ok, text, shown, now = handle.evaluate(
            _LAST_LOOK_JS,
            [aim, row, header[0] if header else None, heard, whole, self._held],
        )
        # What DevTools hits there, read again once the look is done: the
        # same nodes from the hit up the flat tree, and the control named and
        # described as before (_hit_held). A component put in place of a box
        # around the hit, its closed root attached while it was detached
        # (none pushed), or a label turned in a way no script reads, as the
        # look ran, halts.
        if self._node_at(handle, x, y, px, py, offsets) != node:
            raise Escalation(
                "STALE_PAGE", "the control is no longer where the pointer rests"
            )
        if roots is not None and self._roots_now() != roots:
            raise Escalation(
                "STALE_PAGE", "the page's shadow roots changed as the press was read"
            )
        if identity is not None and (
            not isinstance(now, list) or _row_identity(*now) != identity
        ):
            raise Escalation("STALE_PAGE", "the row changed under the pointer")
        if not ok:
            raise Escalation(
                "STALE_PAGE", "the control is no longer where the pointer rests"
            )
        if row_text is not None and (
            text == _UNREADABLE or " ".join(str(text).split()) != row_text
        ):
            raise Escalation("STALE_PAGE", "the row's text changed under the pointer")
        if header is not None:
            if not isinstance(shown, list) or _UNREADABLE in shown:
                raise Escalation(
                    "STALE_PAGE", "the identity header cannot be read with the press"
                )
            header[1]([str(t) for t in shown])

    # -- kernel API -------------------------------------------------------------
    def fill(self, anchor_id: str, text: str) -> None:
        self._step(
            lambda: self._act(
                anchor_id, lambda h: h.fill(str(text), timeout=self.timeout_ms)
            )
        )

    def click(self, anchor_id: str) -> None:
        self._step(
            lambda: self._act(anchor_id, lambda h: self._click_now(h, anchor_id)),
            settle=True,
            anchor_id=anchor_id,
            count_at_press=True,
        )

    def click_row(self, anchor_id: str, index: int) -> None:
        def row(table: Any) -> Any:
            waited = 0
            while True:
                rows = table.query_selector_all("tbody tr")
                if 0 <= int(index) < len(rows) or waited >= self.timeout_ms:
                    break
                _let_go(rows)
                self.page.wait_for_timeout(50)
                waited += 50
            try:
                if not 0 <= int(index) < len(rows):
                    raise Escalation("STALE_PAGE", "the table row is not on screen")
                target = rows[int(index)]
                return self._click_now(target, anchor_id, row=target)
            finally:
                _let_go(rows)

        self._step(
            lambda: self._act(anchor_id, row),
            settle=True,
            anchor_id=anchor_id,
            count_at_press=True,
        )

    def read_text(self, anchor_id: str) -> str:
        # Lines are kept for the write check; the program gets one line.
        raw = self._step(lambda: self._act(anchor_id, lambda h: str(h.inner_text())))
        self._note_read(raw, anchor_id)
        return " ".join(raw.split())

    def is_visible(self, anchor_id: str) -> bool:
        def check() -> bool:
            handle = self._handle(anchor_id, wait=False)
            try:
                return handle is not None and handle.is_visible()
            finally:
                _let_go([handle])

        return self._step(check)

    def read_table(self, anchor_id: str) -> list[dict[str, str]]:
        def read() -> list[dict[str, str]]:
            table = self._handle(anchor_id, wait=False)
            try:
                if table is None or not table.is_visible():
                    return []
                return table.evaluate(
                    """t => {
                        const heads = [...t.querySelectorAll('thead th')].map(
                            h => h.innerText.trim());
                        return [...t.querySelectorAll('tbody tr')].map(tr => {
                            const cells = [...tr.querySelectorAll('td')];
                            const row = {};
                            heads.forEach((h, i) => {
                                row[h] = (cells[i] ? cells[i].innerText : '')
                                    .replace(/\\s+/g, ' ').trim();
                            });
                            return row;
                        });
                    }"""
                )
            finally:
                # The read is done with it: no handle outlives the step.
                _let_go([table])

        return self._note_read(self._step(read), anchor_id)

    def date(self, text: str) -> DateParam:
        try:
            return DateParam.parse(text)
        except ValueError:
            raise Escalation("BAD_DATE", "screen value is not MM/DD/YYYY") from None

    def escalate(self, code: str) -> None:
        raise Escalation(str(code))

    def collect_paginated(
        self,
        *,
        item_anchor: str,
        next_anchor: str,
        copy_anchor: str,
        body_anchor: str,
        identity_anchor: str,
        fields: Mapping[str, str],
        identity: Mapping[str, str],
        empty_anchor: str | None = None,
        skip_statuses: Sequence[str] = ("in error",),
    ) -> list[dict[str, str]]:
        pager = _PlaywrightPager(
            self,
            item_anchor=item_anchor,
            next_anchor=next_anchor,
            copy_anchor=copy_anchor,
            body_anchor=body_anchor,
            identity_anchor=identity_anchor,
            empty_anchor=empty_anchor,
            fields=dict(fields),
        )
        self.clear_interrupts()
        # A copy control that commits is clicked once per item: a clipboard
        # mismatch leaves the row uncertain instead of sending it again.
        retries = 0 if self.catalog.spec(copy_anchor).commits else 2
        return collect_paginated(
            pager,
            identity=identity,
            skip_statuses=skip_statuses,
            copy_retries=retries,
        )

    def collect_list_and_detail(
        self,
        *,
        item_anchor: str,
        next_anchor: str,
        next_disabled_anchor: str,
        identity_anchor: str,
        detail_identity_anchor: str,
        detail_ready_anchor: str,
        fields: Mapping[str, str],
        identity: Mapping[str, str],
        back_anchor: str | None = None,
        empty_anchor: str | None = None,
        skip_statuses: Sequence[str] = ("in error",),
        status_fields: Sequence[str] = ("status",),
    ) -> list[dict[str, str]]:
        pager = _PlaywrightListDetailPager(
            self,
            item_anchor=item_anchor,
            next_anchor=next_anchor,
            next_disabled_anchor=next_disabled_anchor,
            identity_anchor=identity_anchor,
            detail_identity_anchor=detail_identity_anchor,
            detail_ready_anchor=detail_ready_anchor,
            back_anchor=back_anchor,
            empty_anchor=empty_anchor,
            fields=dict(fields),
        )
        self.clear_interrupts()
        return collect_list_and_detail(
            pager,
            identity=identity,
            skip_statuses=skip_statuses,
            status_fields=status_fields,
        )

    # -- session helpers (not exposed to programs) -------------------------------
    def goto(self, url: str) -> None:
        """Open ``url`` on the authorized origin.

        The first call pins the origin from ``url`` itself, before the
        browser moves, so a redirect elsewhere cannot become the origin.
        """
        target = _origin_of(url)
        if self.bound_origin is None:
            if not target:
                raise Escalation("ORIGIN_NOT_PINNED", "the URL has no origin")
            self.bound_origin = target
        if target != self.bound_origin:
            raise Escalation("CROSS_ORIGIN", "the URL is on another origin")
        self.page.goto(url)
        self.page.wait_for_load_state()
        self.require_origin()
        self.settle()

    def screenshot(self) -> bytes:
        """A screenshot of the page, only while it is on the authorized origin.

        The page is checked before and after the capture. Bytes captured
        while the main frame navigated (even away and back) are discarded.
        """
        self.require_origin()
        navigations = self._main_navigations
        left = self._left_origin
        try:
            shot = self.page.screenshot()
        except Exception:
            # A capture cut short by the page leaving is a cross-origin halt,
            # not a browser error.
            if (
                self._main_navigations != navigations
                or self._left_origin != left
                or _origin_of(self.page.url) != self.bound_origin
            ):
                raise Escalation(
                    "CROSS_ORIGIN", "the page navigated during capture"
                ) from None
            raise
        if self._main_navigations != navigations or self._left_origin != left:
            raise Escalation("CROSS_ORIGIN", "the page navigated during capture")
        self.require_origin()
        return shot

    def wait(self, seconds: float) -> None:
        self.page.wait_for_timeout(int(seconds * 1000))


#: ``bodyClips()``: whether the body clips its overflow as its own box, as
#: any box does, rather than handing it to the viewport: the root's
#: overflow is not visible (the root takes the viewport's), or the body or
#: the root has any containment. Shared by the text reader and the aim.
#: Whether a computed ``filter`` hides what it paints: an ``opacity(0)``
#: filter hides a box at opacity 1 (``filterZero``), and a ``url()`` filter
#: may hide or show it (``filterUnknown``). A control under either is never
#: pressed (``filterHides``); text under a ``url()`` filter is neither read
#: nor left out: the reader halts. One rule for a control's paint check and
#: a text's.
#: Whether text set in a computed style ``s`` puts any ink on the screen
#: (``inked``): a fill (``-webkit-text-fill-color``, which follows
#: ``color``) that is not clear, a shadow of a color that is not, a
#: stroke wider than 0 in one, or emphasis marks (``text-emphasis``) in
#: one. "Save" in a clear color shows only by its shadow, or by the red
#: dots set over it: those gone, nothing of it shows. ``clearInk``: whether a
#: computed color is clear (alpha 0). One rule for what text shows and for
#: what a hover may change of it.
_INK_JS = r"""
  const clearInk = v => !v || v === 'transparent'
    || /^rgba\((?:[^,]*,){3}\s*0(\.0*)?\)$|\/\s*0(\.0*)?%?\s*\)$/.test(v);
  const inkColors = v => (v || '').match(
    /(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\([^)]*\)|transparent/g) || [];
  const inked = s => !clearInk(s.webkitTextFillColor || s.color)
    || (s.textShadow !== 'none' && inkColors(s.textShadow).some(c => !clearInk(c)))
    || (parseFloat(s.webkitTextStrokeWidth) > 0 && !clearInk(s.webkitTextStrokeColor))
    || (!/^(none)?$/.test(s.textEmphasisStyle || s.webkitTextEmphasisStyle || '')
      && !clearInk(s.textEmphasisColor || s.webkitTextEmphasisColor));
"""

_FILTER_HIDES_JS = r"""
  const filterUnknown = f => !!f && f !== 'none' && /url\(/.test(f);
  const filterZero = f => !!f && f !== 'none'
    && [...f.matchAll(/opacity\(\s*([-\d.]+)%?\s*\)/g)].some(m => parseFloat(m[1]) <= 0);
  const filterHides = f => filterUnknown(f) || filterZero(f);
"""

#: Whether a box of computed style ``s`` holds a fixed descendant as its
#: containing block, whatever its own ``position``, as Chromium lays it
#: out: a transform (or a scale, rotate or translate), ``transform-style:
#: preserve-3d``, a perspective, a filter or a backdrop filter, layout or
#: paint containment (``contain``, ``content-visibility`` auto or hidden),
#: or a ``will-change`` naming any of them (``holdsFixed``); an absolute one, a box positioned or with
#: ``will-change: position`` too (``holdsAbsolute``). A size container
#: (``container-type``) contains only its size and style: it holds
#: neither, and a "Draft" set 80px past a 12px clip inside one shows. One
#: rule for every clip walk: a ``will-change: transform`` (or ``position``)
#: wrapper inside a closed shadow root's 12px clip keeps that "Draft" as
#: surely as a relative one.
_HOLDS_FIXED_JS = r"""
  const holdsFixed = s => [s.transform, s.scale, s.rotate, s.translate,
    s.perspective, s.filter, s.backdropFilter, s.webkitBackdropFilter]
    .some(v => v && v !== 'none')
    || s.transformStyle === 'preserve-3d'
    || /\b(paint|layout|strict|content)\b/.test(s.contain || '')
    || s.contentVisibility === 'auto' || s.contentVisibility === 'hidden'
    || /(^|[\s,])(transform|scale|rotate|translate|perspective|filter|backdrop-filter|contain|transform-style)([\s,]|$)/
      .test(s.willChange || '');
  const holdsAbsolute = s => s.position !== 'static' || holdsFixed(s)
    || /(^|[\s,])position([\s,]|$)/.test(s.willChange || '');
"""

#: Every concrete ARIA role Playwright knows (WAI-ARIA 1.2's), the first
#: of an element's ``role`` tokens among them its explicit role as
#: Playwright reads it (``explicitRole``, :data:`_EXPLICIT_ROLE_JS`).
_ARIA_ROLES = frozenset(
    """alert alertdialog application article banner blockquote button caption
    cell checkbox code columnheader combobox complementary contentinfo definition
    deletion dialog directory document emphasis feed figure form generic grid
    gridcell group heading img insertion link list listbox listitem log main mark
    marquee math meter menu menubar menuitem menuitemcheckbox menuitemradio
    navigation none note option paragraph presentation progressbar radio
    radiogroup region row rowgroup rowheader scrollbar search searchbox separator
    slider spinbutton status strong subscript superscript switch tab table tablist
    tabpanel term textbox time timer toolbar tooltip tree treegrid treeitem""".split()
)

#: Every concrete role Chromium knows (WAI-ARIA 1.3's, Graphics-ARIA's and
#: DPUB-ARIA's too): the first of an element's ``role`` tokens among them,
#: split at any ASCII whitespace (a vertical tab too) and in any case, is
#: the role the browser gives it (``shownRole``, :func:`_shown_role`):
#: ``role="img button"`` and ``role="graphics-symbol button"`` are
#: images, ``role="none button"`` none.
_SHOWN_ROLES = (
    _ARIA_ROLES
    | frozenset(
        """comment graphics-document graphics-object graphics-symbol image
    sectionfooter sectionheader suggestion""".split()
    )
    | frozenset(
        "doc-" + r
        for r in """abstract acknowledgments afterword appendix backlink biblioentry
    bibliography biblioref chapter colophon conclusion cover credit credits
    dedication endnote endnotes epigraph epilogue errata example footnote
    foreword glossary glossref index introduction noteref notice pagebreak
    pagefooter pageheader pagelist part preface prologue pullquote qna subtitle
    tip toc""".split()
    )
)

#: The roles of an interactive element, a press on anything in it its
#: own: what holds the control a hit is in (``INTERACTIVE``,
#: :data:`_HOLD_HIT_JS`) and what DevTools hits is in (:func:`_is_control`).
_INTERACTIVE_ROLES = frozenset(
    """button link menuitem menuitemcheckbox menuitemradio tab option checkbox
    radio switch treeitem gridcell combobox listbox slider spinbutton textbox
    searchbox scrollbar""".split()
)

#: The elements interactive whatever their role, in the same two places
#: (a ``<summary>`` only as the first summary of its ``<details>``, the
#: disclosure it opens: :func:`_is_control`).
_INTERACTIVE_TAGS = frozenset({"button", "select", "textarea", "summary"})

#: A control of its own by its role, where a row is clicked, where a list
#: item is opened and where a hit is checked (``roleControl``): its role
#: read as the browser reads it, as the hold of a hit and DevTools' hit
#: read it (``shownRole``, :func:`_shown_role`): the first of its ``role``
#: tokens, split at any ASCII whitespace (a vertical tab too) and in any
#: case, that names a concrete role, an interactive one
#: (:data:`_INTERACTIVE_ROLES`). A ``<span role="img button">`` filling a
#: row's cell is an image, the row's; a ``role="combobox"`` in it a control.
#: A gridcell that is a cell of the row pressed (``row``) is the row's own:
#: a grid's row is pressed on its cells, however deep in the tree it renders
#: in (under a display: contents or presentation wrapper, a grid's
#: ``<td>``, the row's shadow root). One in a plain table's cell, or in a
#: row, a table or a control nested in the row's cell, is a control of its
#: own.
_ROLE_JS = (
    "\n  const ROLE_SHOWN = new Set("
    + json.dumps(sorted(_SHOWN_ROLES))
    + ");\n  const CONTROL_ROLES = new Set("
    + json.dumps(sorted(_INTERACTIVE_ROLES))
    + r""");
  const firstRole = e => (e.getAttribute('role') || '').toLowerCase()
    .split(/[ \t\n\v\f\r]+/).find(t => ROLE_SHOWN.has(t));
  const ROW_PARTS = new Set(['row', 'rowgroup', 'grid', 'treegrid', 'table', 'cell',
    'columnheader', 'rowheader']);
  // Whether gridcell e is a cell of row: up the tree it renders in, only
  // through boxes of no role of a table or a control (a wrapper, a
  // presentation one, a gridcell, a grid's <td>) to row.
  const rowsCell = (e, row) => {
    for (let a = domFlatUp(e); a && a.nodeType === 1; a = domFlatUp(a)) {
      if (a === row) return true;
      const role = firstRole(a);
      if (role === 'gridcell') continue;
      const gridTd = !role && a.localName === 'td' && (() => {
        const t = a.closest('table');
        return !!t && /^(grid|treegrid)$/.test(firstRole(t) || '');
      })();
      if (ROW_PARTS.has(role) || CONTROL_ROLES.has(role)
        || (!role && !gridTd && /^(tr|tbody|thead|tfoot|table|td|th)$/.test(a.localName))
        || a.matches('button, a[href], input, select, textarea')) return false;
    }
    return false;
  };
  const roleControl = (e, row = null) => {
    const role = firstRole(e);
    return CONTROL_ROLES.has(role) && !(role === 'gridcell' && !!row && rowsCell(e, row));
  };
"""
)

#: The text nodes the kernel found, through DevTools, slotted into a closed
#: shadow root's hidden box (a wrapper at opacity 0 the page's scripts
#: cannot see), marked before each read (:meth:`PlaywrightAnchorKernel.
#: _mark_closed_hidden`); those under a ``url()`` filter there; and what the
#: boxes around a closed root's slot do to each node in it (``closedClips``
#: in :data:`_QUAD_JS`).
_CLOSED_HIDDEN_KEY = "openadapt.closedHidden"
_CLOSED_UNKNOWN_KEY = "openadapt.closedUnknown"
_CLOSED_CLIP_KEY = "openadapt.closedClips"

#: Where :data:`_HOLD_HIT_JS` leaves its check of the element hit inside a
#: closed shadow root, on that element's document.
_HELD_HIT_KEY = "openadapt.heldHit"

#: A box turned or skewed, as shown, for every clip walk (where a control
#: is pressed, which text shows, where a list row is clicked): ``linear``
#: is the 2D part of how a box shows, by its transforms and those of every
#: box around it (null on a motion path or in 3D); ``paddingQuad`` its
#: padding box on screen as four corners (its local corners inside the
#: borders, taken through ``linear``, placed where its border box's bounds
#: are; null when that cannot be worked out, ``[]`` for none);
#: ``inQuads`` whether a point is inside every quad; ``facing`` how a box
#: shows, ``[fx, fy]``, -1 for an axis reflected, null when turned or
#: skewed.
#: The DOM's own walk up a page, read past any control a form names after
#: one of its properties (``<input name="parentNode">`` is the form's
#: ``parentNode``, whose ``parentNode`` is the form again: a walk that never
#: ends): each step taken by the DOM's own getter (``domParentNode``,
#: ``domParentElement``, ``domSlot``, ``domHost``, ``domShadowRoot``,
#: ``domNodeType``), for a node of any frame. ``var``, so every script
#: that takes it in, once or twice, declares it alike.
_UP_JS = r"""
  var domGet = (cls, name) => Object.getOwnPropertyDescriptor(cls.prototype, name).get;
  var domNodeTypeOf = domGet(Node, 'nodeType');
  var domParentNodeOf = domGet(Node, 'parentNode');
  var domParentElementOf = domGet(Node, 'parentElement');
  var domElementSlot = domGet(Element, 'assignedSlot');
  var domTextSlot = domGet(Text, 'assignedSlot');
  var domShadowRootOf = domGet(Element, 'shadowRoot');
  var domHostOf = domGet(ShadowRoot, 'host');
  var domNodeType = n => domNodeTypeOf.call(n);
  var domParentNode = n => domParentNodeOf.call(n);
  var domParentElement = n => domParentElementOf.call(n);
  var domSlot = n => {
    const t = domNodeType(n);
    return t === 1 ? domElementSlot.call(n) : t === 3 ? domTextSlot.call(n) : null;
  };
  var domShadowRoot = n => domNodeType(n) === 1 ? domShadowRootOf.call(n) : null;
  // The host of a shadow root; null for any other node.
  var domHost = n => {
    if (!n || domNodeType(n) !== 11) return null;
    try {
      return domHostOf.call(n);
    } catch (e) {
      return null;
    }
  };
  // An element's own attributes and selector match, never a control a form
  // names "hasAttribute", "getAttribute" or "matches".
  var domHasAttr = (e, a) => Element.prototype.hasAttribute.call(e, a);
  var domAttr = (e, a) => Element.prototype.getAttribute.call(e, a);
  var domMatches = (e, sel) => Element.prototype.matches.call(e, sel);
  // An element's aria-disabled as Playwright and ARIA read it: "true" (in
  // any case) disables, "false" overrides one above, anything else ("",
  // " true") is unset, and the walk goes on up.
  var domAriaDisabled = e => {
    if (!domHasAttr(e, 'aria-disabled')) return null;
    const v = domAttr(e, 'aria-disabled').toLowerCase();
    return v === 'true' ? true : v === 'false' ? false : null;
  };
  // Up the tree a node renders in: its slot, else its parent element, else
  // the host of the shadow root it is in.
  var domFlatUp = n => domSlot(n) || domParentElement(n) || domHost(domParentNode(n)) || null;
"""


_QUAD_JS = (
    _UP_JS
    + """
  const quadUp = e => domFlatUp(e);
  // Each node slotted into a closed shadow root, and each node in it, to
  // what the boxes around its slot do to it, out of reach of a walk from
  // it (assignedSlot is null there): ``clip``, ``quads`` and ``ells`` (an
  // ellipsis a box there draws), as clipBox takes them, and, on a slotted
  // node, ``chain``, the 2D part of the
  // transforms of the boxes from its slot up to the shadow root (null on a
  // motion path or in 3D). Set by _CLOSED_SLOT_HIDDEN_JS before each read.
  const closedClips = document[Symbol.for('"""
    + _CLOSED_CLIP_KEY
    + """')];
  // The 2D part of one box's own transforms (none for an inline box or
  // one with no box), null on a motion path or in 3D.
  const ownLinear = s => {
    let own = new DOMMatrix();
    if (s.display === 'contents' || s.display === 'inline') return own;
    if ((s.offsetPath && s.offsetPath !== 'none')
        || (s.perspective && s.perspective !== 'none')) return null;
    if (s.rotate && s.rotate !== 'none') {
      if (!/^-?[\\d.]+(deg|rad|grad|turn)$/.test(s.rotate)) return null;
      own = own.multiply(new DOMMatrix(`rotate(${s.rotate})`));
    }
    if (s.scale && s.scale !== 'none') {
      const [kx, ky = kx] = s.scale.split(/\\s+/).map(parseFloat);
      own = own.scale(kx, ky);
    }
    if (s.transform && s.transform !== 'none') {
      own = own.multiply(new DOMMatrix(s.transform));
    }
    return own.is2D ? own : null;
  };
  const linear = a => {
    let m = new DOMMatrix();
    for (let e = a; e; e = quadUp(e)) {
      const own = ownLinear(getComputedStyle(e));
      if (!own) return null;
      m = own.multiply(m);
      // Slotted into a closed shadow root: the boxes around its slot turn
      // it too.
      const held = closedClips && closedClips.get(e);
      if (held && 'chain' in held) {
        if (!held.chain) return null;
        m = new DOMMatrix(held.chain).multiply(m);
      }
    }
    return m;
  };
  const paddingQuad = (a, s, q, cx = true, cy = true) => {
    const m = linear(a);
    if (!m) return null;
    const W = a.offsetWidth, H = a.offsetHeight;
    const map = ([x, y]) => [m.a * x + m.c * y, m.b * x + m.d * y];
    const outer = [[0, 0], [W, 0], [W, H], [0, H]].map(map);
    const xs = outer.map(p => p[0]), ys = outer.map(p => p[1]);
    if (Math.abs(Math.max(...xs) - Math.min(...xs) - q.width) > 1
        || Math.abs(Math.max(...ys) - Math.min(...ys) - q.height) > 1) return null;
    const tx = q.left - Math.min(...xs), ty = q.top - Math.min(...ys);
    const b = k => parseFloat(s[`border${k}Width`]) || 0;
    // An axis it does not clip on is left open: a strip, cut as a quad.
    const [l, r] = cx ? [b('Left'), W - b('Right')] : [-1e6, 1e6];
    const [t, d] = cy ? [b('Top'), H - b('Bottom')] : [-1e6, 1e6];
    if (r <= l || d <= t) return [];
    return [[l, t], [r, t], [r, d], [l, d]].map(p => {
      const [u, v] = map(p);
      return [u + tx, v + ty];
    });
  };
  const inQuads = (quads, x, y) => quads.every(Q => {
    if (!Q.length) return false;
    let pos = false, neg = false;
    for (let i = 0; i < 4; i++) {
      const [x1, y1] = Q[i], [x2, y2] = Q[(i + 1) % 4];
      const c = (x2 - x1) * (y - y1) - (y2 - y1) * (x - x1);
      if (c > 1e-6) pos = true;
      if (c < -1e-6) neg = true;
    }
    return !(pos && neg);
  });
  // Convex polygon P (corners in order) cut to convex polygon Q, either
  // winding (Sutherland-Hodgman): the part of P inside Q; none for a Q of
  // no area.
  const cutTo = (P, Q) => {
    let twice = 0;
    for (let i = 0; i < Q.length; i++) {
      const [x1, y1] = Q[i], [x2, y2] = Q[(i + 1) % Q.length];
      twice += x1 * y2 - x2 * y1;
    }
    if (Math.abs(twice) < 1e-9) return [];
    const dir = Math.sign(twice);
    for (let i = 0; i < Q.length && P.length; i++) {
      const [x1, y1] = Q[i], [x2, y2] = Q[(i + 1) % Q.length];
      const side = ([x, y]) => dir * ((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1));
      const out = [];
      P.forEach((a, j) => {
        const b = P[(j + 1) % P.length], sa = side(a), sb = side(b);
        if (sa >= 0) out.push(a);
        if ((sa >= 0) !== (sb >= 0)) {
          const k = sa / (sa - sb);
          out.push([a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k]);
        }
      });
      P = out;
    }
    return P;
  };
  // The area of convex polygon P left inside bounds [l, t, r, b] and every
  // quad, exactly: a narrow turned strip over a glyph keeps what it shows,
  // where points sampled on the glyph may all miss it.
  const shownArea = (P, quads, [l, t, r, b]) => {
    const xs = P.map(p => p[0]), ys = P.map(p => p[1]);
    const [l0, r0] = [Math.max(l, Math.min(...xs)), Math.min(r, Math.max(...xs))];
    const [t0, b0] = [Math.max(t, Math.min(...ys)), Math.min(b, Math.max(...ys))];
    if (!(r0 > l0 && b0 > t0)) return 0;
    let cut = cutTo(P, [[l0, t0], [r0, t0], [r0, b0], [l0, b0]]);
    for (const Q of quads) cut = Q.length ? cutTo(cut, Q) : [];
    let twice = 0;
    cut.forEach(([x1, y1], i) => {
      const [x2, y2] = cut[(i + 1) % cut.length];
      twice += x1 * y2 - x2 * y1;
    });
    return Math.abs(twice) / 2;
  };
  const facing = a => {
    let fx = 1, fy = 1;
    for (let e = a; e; e = quadUp(e)) {
      const s = getComputedStyle(e);
      if (s.rotate && s.rotate !== 'none') return null;
      if (s.offsetPath && s.offsetPath !== 'none') return null;
      if (s.scale && s.scale !== 'none') {
        const [kx, ky = kx] = s.scale.split(/\\s+/).map(parseFloat);
        fx *= Math.sign(kx) || 1;
        fy *= Math.sign(ky) || 1;
      }
      if (s.transform && s.transform !== 'none') {
        const m = new DOMMatrixReadOnly(s.transform);
        if (!m.is2D || Math.abs(m.b) > 1e-6 || Math.abs(m.c) > 1e-6) return null;
        fx *= Math.sign(m.a) || 1;
        fy *= Math.sign(m.d) || 1;
      }
    }
    return [fx, fy];
  };
  // Paint containment clips a box's content to its padding box, whatever
  // its overflow.
  const paints = s => /paint|strict|content/.test(s.contain);
"""
)

_BODY_CLIPS_JS = """
  const bodyClips = () => {
    const b = document.body, r = document.documentElement;
    if (!b || !r) return false;
    const bs = getComputedStyle(b), rs = getComputedStyle(r);
    const held = st => !!st.contain && st.contain !== 'none';
    return held(bs) || held(rs) || rs.overflowX !== 'visible'
      || rs.overflowY !== 'visible';
  };
"""

#: Text that cannot be read (``Unreadable``, a CSS counter's value), CSS
#: escapes undone (``unescapeCss``), a CSS ``content`` value token by token
#: (``contentTokens``) and the text it shows (``contentText``), for every reader of generated text: the page's
#: scripts (:data:`_LOOK_JS`) and DevTools in a closed shadow root
#: (:data:`_TEXT_SHOWN_JS`).
_CONTENT_TEXT_JS = r"""
  const unescapeCss = s => s.replace(/\\([0-9a-fA-F]{1,6})\s?|\\([\s\S])/g,
    (m, hex, ch) => hex ? String.fromCodePoint(parseInt(hex, 16)) : ch);
  // Text shown that cannot be read here (a CSS counter's value): whoever
  // reads it halts rather than take the rest as all the screen shows.
  class Unreadable extends Error {}
  // A CSS ``content`` value token by token, up to an unquoted "/" (the
  // alternative text, not shown): each string ({str}, escapes undone), each
  // function ({fn, args}: url(), a gradient, attr(), counter()) and each
  // keyword ({ident}: open-quote, no-close-quote). What is inside a string
  // is never a function: "url(test)" is text.
  const contentTokens = c => {
    const out = [];
    for (let i = 0; i < c.length;) {
      const ch = c[i];
      if (ch === '/') break;
      if (ch === '"' || ch === "'") {
        let j = i + 1;
        while (j < c.length && c[j] !== ch) j += c[j] === '\\' ? 2 : 1;
        out.push({str: unescapeCss(c.slice(i + 1, j))});
        i = j + 1;
        continue;
      }
      const fn = /^(-?[-\w]+)\(/.exec(c.slice(i));
      if (!fn) {
        const id = /^-?[-\w]+/.exec(c.slice(i));
        if (id) out.push({ident: id[0].toLowerCase()});
        i += id ? id[0].length : 1;
        continue;
      }
      let j = i + fn[0].length, level = 1, q = null;
      for (; j < c.length && level; j++) {
        const d = c[j];
        if (d === '\\') { j++; continue; }
        if (q) { if (d === q) q = null; continue; }
        if (d === '"' || d === "'") q = d;
        else if (d === '(') level++;
        else if (d === ')') level--;
      }
      out.push({fn: fn[1].toLowerCase(), args: c.slice(i + fn[0].length, j - 1)});
      i = j;
    }
    return out;
  };
  // The text shown by a CSS ``content`` value: its strings and attr()
  // values. Images and other functions (url(), gradients) show no text. A
  // counter's value is not read here: Unreadable, never left out.
  const contentText = (el, c) => {
    let out = '';
    for (const t of contentTokens(c)) {
      if ('str' in t) out += t.str;
      else if (/^counters?$/.test(t.fn || '')) throw new Unreadable('counter() text');
      else if (t.fn === 'attr') {
        const name = /^\s*([-\w]+)/.exec(t.args);
        if (name) out += el.getAttribute(name[1]) || '';
      }
    }
    return out;
  };
"""

#: Whether a box paints anything of its own (``paintsBox``: a background,
#: a border, a border image, an outline, a shadow or a text decoration;
#: ``paintsOutside`` past its box), and its painted size (``paintedSize``,
#: padding and borders included). One rule for every ``::before`` or
#: ``::after`` box, in an open shadow root or a closed one: a content ""
#: overlay with a white background hides the text under it alike.
_PAINTS_JS = r"""
  // Whether a computed color is fully transparent: its alpha (after a
  // slash, or rgba()'s fourth part) is 0.
  const clear = c => {
    if (!c || c === 'transparent') return true;
    const m = /^[\w-]+\((.*)\)$/.exec(c.trim());
    if (!m) return false;
    const parts = m[1].includes('/') ? m[1].split('/') : m[1].split(',');
    return (m[1].includes('/') || parts.length === 4)
      && parseFloat(parts[parts.length - 1]) === 0;
  };
  // A box's painted size, [width, height]: its border box, padding and
  // borders included (content "" with width 0 and wide padding paints).
  const paintedSize = s => [['Left', 'Right', 'width'], ['Top', 'Bottom', 'height']]
    .map(([a, b, d]) => (parseFloat(s[d]) || 0) + (parseFloat(s[`padding${a}`]) || 0)
      + (parseFloat(s[`padding${b}`]) || 0) + (parseFloat(s[`border${a}Width`]) || 0)
      + (parseFloat(s[`border${b}Width`]) || 0));
  // Whether pseudo-element style s paints anything of its own box: a
  // background, a border side of some width, style and color, an outline
  // or text decoration in a color not clear (one in a transparent
  // currentColor draws nothing), or a shadow.
  // A border image paints whatever the border's color (a transparent
  // border with a fill image paints over the whole box).
  const paintsBox = s => s.backgroundImage !== 'none' || !clear(s.backgroundColor)
    || ['Top', 'Right', 'Bottom', 'Left'].some(k => parseFloat(s[`border${k}Width`]) > 0
      && !['none', 'hidden'].includes(s[`border${k}Style`])
      && !clear(s[`border${k}Color`]))
    || (!!s.borderImageSource && s.borderImageSource !== 'none')
    || paintsOutside(s)
    || ((s.textDecorationLine || 'none') !== 'none' && !clear(s.textDecorationColor));
  // Whether a computed shadow list (box-shadow, text-shadow) paints: one
  // layer of it in a color that is not clear ("0 0 1px transparent" draws
  // nothing). A layer whose color cannot be read is taken to paint.
  const shadowInk = v => !!v && v !== 'none' && v.split(/,(?![^(]*\))/).some(layer => {
    const c = layer.match(/(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\([^)]*\)|transparent/);
    return !c || !clear(c[0]);
  });
  // Whether style s paints past its box, so even a box of no size paints:
  // a shadow (spread 200px around a 0x0 box), an outline, or a border image
  // set past the box by an outset above 0 on some side (a bare number is
  // that many border widths). An outline paints only in a color not clear;
  // one of style auto, Chromium's focus ring, at any width (0px auto red
  // draws a ring), any other style only wider than 0.
  const outsetPast = s => {
    const v = (s.borderImageOutset || '0').trim().split(/\s+/);
    const sides = [v[0], v[1] || v[0], v[2] || v[0], v[3] || v[1] || v[0]];
    return ['Top', 'Right', 'Bottom', 'Left'].some((k, i) => {
      const n = parseFloat(sides[i]) || 0;
      return /^[\d.]+$/.test(sides[i])
        ? n * (parseFloat(s[`border${k}Width`]) || 0) > 0 : n > 0;
    });
  };
  const paintsOutside = s => shadowInk(s.boxShadow)
    || (!!s.borderImageSource && s.borderImageSource !== 'none' && outsetPast(s))
    || ((s.outlineStyle === 'auto'
      || (s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0))
      && !clear(s.outlineColor));
  // Whether el's ::before or ::after box (which) is laid out in its lines,
  // or paints over them: in flow, any; set absolutely or fixed, one that
  // shows (not hidden, faded, its own opacity or fadedEl()'s) and has text,
  // or a box that paints (content "" with a white background over the
  // text hides it).
  const generatedCounts = (el, which, fadedEl = () => false) => {
    const ps = getComputedStyle(el, which);
    const c = ps.content;
    const bare = c === '""' && !paintsOutside(ps)
      && (paintedSize(ps).some(v => v <= 0) || !paintsBox(ps));
    if (/^(absolute|fixed)$/.test(ps.position) && (bare
        || ps.visibility !== 'visible' || parseFloat(ps.opacity) <= 0
        || filterZero(ps.filter) || fadedEl())) return false;
    return !!c && c !== 'none' && c !== 'normal' && ps.display !== 'none';
  };
"""


def _pw_drops_soft_hyphen(version: str | None) -> bool:
    """Whether Playwright ``version`` drops soft hyphens (U+00AD) from text
    as it matches it, as it has from 1.51.0 on (1.44 keeps them:
    ``In&shy;voice`` is no "Invoice" there). None (no Playwright here) is
    read as the newest."""
    if version is None:
        return True
    nums = [int(n) for n in re.findall(r"\d+", version)[:2]]
    return tuple(nums) >= (1, 51)


def _installed_playwright() -> str | None:
    try:
        return importlib.metadata.version("playwright")
    except importlib.metadata.PackageNotFoundError:
        return None


#: Whether the Playwright installed here drops soft hyphens from text
#: (:func:`_pw_drops_soft_hyphen`), and the characters its text matching
#: drops, as a JavaScript class body: every port of its matching here
#: (:data:`_PW_QUERY_JS`, :data:`_EMPTY_ALONE_JS`, :func:`_pw_spaces`)
#: matches text as the one installed does.
_PW_DROPS_SOFT_HYPHEN = _pw_drops_soft_hyphen(_installed_playwright())
_PW_DROPPED_JS = "\\u200b\\u00ad" if _PW_DROPS_SOFT_HYPHEN else "\\u200b"


def _pw_refuses_light(version: str | None) -> bool:
    """Whether Playwright ``version`` refuses the ``:light`` text and
    attribute engines (``text:light``, ``id:light``, ``data-testid:light``,
    ``data-test-id:light``, ``data-test:light``), as it has from 1.58.0
    on: a selector of one throws once it matches anything (1.44 matches
    them; ``css:light`` stays). None (no Playwright here) is read as the
    newest."""
    if version is None:
        return True
    nums = [int(n) for n in re.findall(r"\d+", version)[:2]]
    return tuple(nums) >= (1, 58)


def _pw_reads_aria_disabled_up(version: str | None) -> bool:
    """Whether Playwright ``version`` reads aria-disabled as it has from
    1.52.0 on: only for an element whose own role aria-disabled disables,
    then on every element up from it, whatever its role. Before, every
    element up from it of such a role is read, whatever the element's own
    role (a ``<span>`` in a ``<fieldset aria-disabled="true">`` is disabled
    on 1.44, enabled on 1.52). None (no Playwright here) is read as the
    newest."""
    if version is None:
        return True
    nums = [int(n) for n in re.findall(r"\d+", version)[:2]]
    return tuple(nums) >= (1, 52)


def _pw_places_headers(version: str | None) -> bool:
    """Whether Playwright ``version`` gives a ``<th>`` with no ``scope`` a
    role by where it sits (a column or row header, or none), as it has
    from 1.57.0 on; before, it is a cell (a gridcell in a grid), which
    aria-disabled never disables. None (no Playwright here) is read as the
    newest."""
    if version is None:
        return True
    nums = [int(n) for n in re.findall(r"\d+", version)[:2]]
    return tuple(nums) >= (1, 57)


def _pw_at(version: str | None, at: tuple[int, int]) -> bool:
    """Whether Playwright ``version`` is ``at`` (major, minor) or later.
    None (no Playwright here) is read as the newest."""
    if version is None:
        return True
    nums = [int(n) for n in re.findall(r"\d+", version)[:2]]
    return tuple(nums) >= at


#: How the Playwright installed here reads aria-disabled and header cells
#: (:func:`_pw_reads_aria_disabled_up`, :func:`_pw_places_headers`), for
#: the enabled wait (:data:`_ENABLED_JS`), and the rules by which it picks
#: the element it asks (a label's control, the button a node is in), by
#: version (:func:`_pw_at`): from 1.46 a link in a label is asked itself;
#: from 1.50 so is a label with no control; from 1.52 a disabled
#: fieldset's first legend is not disabled; from 1.54 an option in a
#: disabled optgroup is; from 1.65 an option or optgroup in a label is
#: asked itself.
_PW_READS_ARIA_DISABLED_UP = _pw_reads_aria_disabled_up(_installed_playwright())
_PW_PLACES_HEADERS = _pw_places_headers(_installed_playwright())
_PW_ENABLED_RULES = {
    f"at{a}{b}": _pw_at(_installed_playwright(), (a, b))
    for a, b in ((1, 46), (1, 50), (1, 52), (1, 54), (1, 65))
}

#: The engines the Playwright installed here refuses
#: (:func:`_pw_refuses_light`): never matched here either, matching or
#: not (where Playwright, matching nothing, returns none), so a selector
#: holding one halts as one of an engine never ported does.
_PW_REFUSED_ENGINES = (
    frozenset(
        f"{name}:light"
        for name in ("text", "id", "data-testid", "data-test-id", "data-test")
    )
    if _pw_refuses_light(_installed_playwright())
    else frozenset()
)

#: Playwright's own selector engine (1.61's ``querySelectorAll``), for
#: :data:`_LOOK_JS`, matched in the task that reads what it finds: no
#: Playwright query apart from the read, whose elements the page could
#: change, by any means, before the read took them. ``pqAll(raw)`` takes a
#: selector's ``>>`` parts as Playwright splits them, each in the elements
#: the part before took, in Playwright's order: ``css`` (with
#: Playwright's ``:has()``, ``:is()``, ``:where()``, ``:not()``,
#: ``:scope``, ``:visible``, ``:has-text()``, ``:text()``, ``:text-is()``
#: and ``:text-matches()``, any case, escapes decoded, through open shadow
#: roots), ``css:light``, ``text``, ``text:light``, ``internal:text``,
#: ``id``, ``data-testid``, ``data-test-id``, ``data-test`` (and their
#: ``:light``, but none of those the Playwright installed refuses:
#: :data:`_PW_REFUSED_ENGINES`), ``nth`` and ``visible``. Any other engine
#: (``role``, ``xpath``, ``internal:has``, ...), a capture or a layout
#: pseudo-class throws a SyntaxError: never matched here, the caller
#: halts. The whole selector is checked before any part is matched
#: (``pqValid``, ``pqCheck``): one refused after a part that matched
#: nothing is refused all the same. ``pqAsked``
#: is set once a text predicate is evaluated: what a hidden element's text
#: says took part in the match.
_PW_QUERY_JS = (
    _UP_JS
    + r"""
  let pqAsked = false;
  const pqNo = why => new SyntaxError('openadapt: ' + why);
  const pqSkip = e => e.nodeName === 'SCRIPT' || e.nodeName === 'NOSCRIPT'
    || e.nodeName === 'STYLE'
    || !!(e.ownerDocument && e.ownerDocument.head && e.ownerDocument.head.contains(e));
  const pqNorm = t => t.replace(/["""
    + _PW_DROPPED_JS
    + r"""]/g, '').trim().replace(/\s+/g, ' ');
  const pqTexts = new Map();
  // An element's text as Playwright's elementText reads it: all of it
  // (its shadow root's after), each run right in it, a button or submit
  // input's value; nothing of a script, style, noscript or the head.
  const pqText = root => {
    let v = pqTexts.get(root);
    if (v) return v;
    v = {full: '', normalized: '', immediate: []};
    if (!pqSkip(root)) {
      if (root instanceof HTMLInputElement && (root.type === 'submit' || root.type === 'button')) {
        v = {full: root.value, normalized: pqNorm(root.value), immediate: [root.value]};
      } else {
        let run = '';
        for (let c = root.firstChild; c; c = c.nextSibling) {
          if (c.nodeType === 3) {
            v.full += c.nodeValue || '';
            run += c.nodeValue || '';
          } else if (c.nodeType !== 8) {
            if (run) v.immediate.push(run);
            run = '';
            if (c.nodeType === 1) v.full += pqText(c).full;
          }
        }
        if (run) v.immediate.push(run);
        if (root.shadowRoot) v.full += pqText(root.shadowRoot).full;
        if (v.full) v.normalized = pqNorm(v.full);
      }
    }
    pqTexts.set(root, v);
    return v;
  };
  const pqTextOf = (el, m) => {
    if (pqSkip(el) || !m(pqText(el))) return 'none';
    for (let c = el.firstChild; c; c = c.nextSibling) {
      if (c.nodeType === 1 && m(pqText(c))) return 'selfAndChildren';
    }
    if (el.shadowRoot && m(pqText(el.shadowRoot))) return 'selfAndChildren';
    return 'self';
  };
  const pqUnquote = s => {
    s = s.substring(1, s.length - 1);
    const r = [];
    for (let i = 0; i < s.length;) {
      if (s[i] === '\\' && i + 1 < s.length) i++;
      r.push(s[i++]);
    }
    return r.join('');
  };
  const pqStrict = want => t => (!want && !t.immediate.length)
    || t.immediate.some(s => pqNorm(s) === want);
  // A text= body read as Playwright's createTextMatcher reads it.
  const pqTextMatcher = (sel, internal) => {
    if (sel[0] === '/' && sel.lastIndexOf('/') > 0) {
      const cut = sel.lastIndexOf('/');
      const re = new RegExp(sel.substring(1, cut), sel.substring(cut + 1));
      return {kind: 'regex', matcher: t => re.test(t.full)};
    }
    const unquote = internal ? s => JSON.parse(s) : pqUnquote;
    let strict = false;
    const n = sel.length;
    if (n > 1 && sel[0] === '"' && sel[n - 1] === '"') {
      sel = unquote(sel);
      strict = true;
    } else if (internal && n > 1 && sel[0] === '"' && sel[n - 2] === '"' && sel[n - 1] === 'i') {
      sel = unquote(sel.substring(0, n - 1));
    } else if (internal && n > 1 && sel[0] === '"' && sel[n - 2] === '"' && sel[n - 1] === 's') {
      sel = unquote(sel.substring(0, n - 1));
      strict = true;
    } else if (n > 1 && sel[0] === "'" && sel[n - 1] === "'") {
      sel = unquote(sel);
      strict = true;
    }
    if (typeof sel !== 'string') throw pqNo('text is not a string');
    sel = pqNorm(sel);
    if (strict) {
      return internal ? {kind: 'strict', matcher: t => t.normalized === sel}
        : {kind: 'strict', matcher: pqStrict(sel)};
    }
    const low = sel.toLowerCase();
    return {kind: 'lax', matcher: t => t.normalized.toLowerCase().includes(low)};
  };
  const pqHost = e => domParentElement(e) || domHost(domParentNode(e)) || null;
  const pqParent = (e, cx) => e === cx.scope ? null
    : cx.pierce ? pqHost(e) : domParentElement(e);
  const pqPrev = (e, cx) => e === cx.scope ? null : e.previousElementSibling;
  // Playwright's isElementVisible: a box of some size, visibility visible,
  // checkVisibility; with display: contents, a child that is.
  const pqVisible = el => {
    const s = getComputedStyle(el);
    if (s.display === 'contents') {
      for (let c = el.firstChild; c; c = c.nextSibling) {
        if (c.nodeType === 1 && pqVisible(c)) return true;
        if (c.nodeType === 3) {
          const range = document.createRange();
          range.selectNode(c);
          const r = range.getBoundingClientRect();
          if (r.width > 0 && r.height > 0) return true;
        }
      }
      return false;
    }
    if (el.checkVisibility && !el.checkVisibility()) return false;
    if (s.visibility !== 'visible') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const pqSort = els => {
    const entries = new Map(), roots = [], out = [];
    const add = e => {
      let entry = entries.get(e);
      if (entry) return entry;
      const p = pqHost(e);
      if (p) add(p).children.push(e);
      else roots.push(e);
      entry = {children: [], taken: false};
      entries.set(e, entry);
      return entry;
    };
    for (const e of els) add(e).taken = true;
    const visit = e => {
      const entry = entries.get(e);
      if (entry.taken) out.push(e);
      if (entry.children.length > 1) {
        const set = new Set(entry.children);
        entry.children = [];
        for (const first of [e.firstElementChild,
          e.shadowRoot ? e.shadowRoot.firstElementChild : null]) {
          for (let c = first; c && entry.children.length < set.size; c = c.nextElementSibling) {
            if (set.has(c)) entry.children.push(c);
          }
        }
      }
      entry.children.forEach(visit);
    };
    roots.forEach(visit);
    return out;
  };
  const pqCSS = (cx, css) => {
    let out = [];
    const query = root => {
      out = out.concat([...root.querySelectorAll(css)]);
      if (!cx.pierce) return;
      if (root.shadowRoot) query(root.shadowRoot);
      for (const e of root.querySelectorAll('*')) if (e.shadowRoot) query(e.shadowRoot);
    };
    query(cx.scope);
    return out;
  };
  // Playwright's CSS, parsed as its parseCSS parses it: a list of complex
  // selectors, each of simple ones ({css the browser matches, functions
  // Playwright matches}) and the combinator after each.
  const PQ_OWN = new Set(['not', 'is', 'where', 'has', 'scope', 'light', 'visible',
    'text', 'text-matches', 'text-is', 'has-text']);
  const PQ_NOT_HERE = new Set(['above', 'below', 'right-of', 'left-of', 'near', 'nth-match']);
  // CSS with its comments taken out (outside its strings), as Playwright's
  // parser reads them: no token, the tokens on either side joined
  // ("./**/flag" and ".fl/**/ag" are ".flag"), a hex escape just before
  // one ended there. One left open is refused; so, where Playwright reads
  // a selector (not in [...] or a function the browser reads, as
  // :nth-child(), whose tokens it joins: "[data-code=id/**/12]" is
  // "[data-code=id12]"; ":\69s(" names :is), is one it cannot read
  // across: a name or escape before it and a digit or a function after
  // it (".fl/**/1", ":has-te/**/xt(...)"), a lone "#" before it
  // ("#/**/flag": no name follows the "#") or a number after it
  // (".f/**/-1", ".flag/**/.5").
  const pqUncomment = src => {
    let out = '', last = '', quote = null;
    const reads = [];
    for (let i = 0; i < src.length;) {
      const c = src[i];
      if (c === '\\') {
        last = src.slice(i, escapeEnd(src, i));
        out += last;
        i += last.length;
        continue;
      }
      if (quote) {
        if (c === quote) quote = null;
      } else if (c === '"' || c === "'") {
        quote = c;
      } else if (c === '[') {
        reads.push(false);
      } else if (c === '(') {
        // The function named just before, its escapes decoded (":\69s(" is
        // ":is("), as Playwright's parser names it.
        const at = out.lastIndexOf(':');
        const [own, after] = at < 0 ? ['', -1] : pseudoAt(out, at);
        reads.push(after === out.length && (PQ_OWN.has(own) || PQ_NOT_HERE.has(own)));
      } else if ((c === ')' || c === ']') && reads.length) {
        reads.pop();
      } else if (c === '/' && src[i + 1] === '*') {
        const close = src.indexOf('*/', i + 2);
        if (close === -1) throw pqNo('unclosed comment');
        i = close + 2;
        // Inside [...] or a function the browser reads, tokens are copied
        // as they come, joined across it ("[data-code=id/**/12]" is
        // "[data-code=id12]"); only where Playwright reads a selector
        // does it fail to read across one.
        const named = last[0] === '\\' || /^[-\w\u0080-\uffff]$/.test(last);
        // The name after it read whole, each escape with the one space
        // that ends it ("\\78 t(" is "xt("), up to a "(" or not.
        let j = i;
        while (j < src.length) {
          if (src[j] === '\\') j = escapeEnd(src, j);
          else if (/[-\w]/.test(src[j]) || src.charCodeAt(j) > 0x7f) j++;
          else break;
        }
        if (reads.every(Boolean) && ((named
            && (/^[0-9]/.test(src.slice(i)) || src[j] === '('))
            || last === '#' || /^[+-]?\.?[0-9]/.test(src.slice(i)))) {
          throw pqNo('a comment Playwright cannot read across');
        }
        if (/^\\[0-9a-fA-F]{1,6}$/.test(last) && !out.endsWith(last + ' ')) out += ' ';
        continue;
      }
      out += c;
      last = c;
      i++;
    }
    return out;
  };
  const pqParsed = new Map();
  const pqCss = given => {
    if (pqParsed.has(given)) return pqParsed.get(given);
    const src = pqUncomment(given);
    let i = 0;
    const space = c => c === ' ' || c === '\t' || c === '\n' || c === '\r' || c === '\f';
    const ws = () => {
      while (i < src.length && space(src[i])) i++;
    };
    const combinator = () => i < src.length && '>+~'.includes(src[i]);
    const end = () => i >= src.length || src[i] === ',' || src[i] === ')'
      || combinator() || space(src[i]);
    const ident = () => {
      const from = i;
      while (i < src.length) {
        if (src[i] === '\\') i = escapeEnd(src, i);
        else if (/[-\w]/.test(src[i]) || src.charCodeAt(i) > 0x7f) i++;
        else break;
      }
      return src.slice(from, i);
    };
    // Past a quoted string or a bracketed or parenthesized run, its source.
    const skip = () => {
      const from = i, open = src[i];
      if (open === '"' || open === "'") {
        for (i++; i < src.length && src[i] !== open; i++) if (src[i] === '\\') i++;
        if (i >= src.length) throw pqNo('unclosed string');
        i++;
        return src.slice(from, i);
      }
      const close = open === '[' ? ']' : ')';
      for (i++; i < src.length && src[i] !== close;) {
        if (src[i] === '\\') i = escapeEnd(src, i);
        else if ('"\'(['.includes(src[i])) skip();
        else i++;
      }
      if (i >= src.length) throw pqNo('unclosed ' + open);
      i++;
      return src.slice(from, i);
    };
    const string = () => {
      const raw = skip(), q = raw[0];
      let out = '';
      for (let j = 1; j < raw.length - 1;) {
        if (raw[j] === '\\') {
          if (raw[j + 1] === '\n') { j += 2; continue; }
          const stop = escapeEnd(raw, j);
          out += unescapeCss(raw.slice(j, stop));
          j = stop;
        } else if (raw[j] === '\n' || raw[j] === q) {
          throw pqNo('bad string');
        } else {
          out += raw[j++];
        }
      }
      return out;
    };
    const args = () => {
      const out = [];
      for (;;) {
        ws();
        out.push(src[i] === '"' || src[i] === "'" ? string() : complex());
        ws();
        if (src[i] !== ',') return out;
        i++;
      }
    };
    const simple = () => {
      let css = '';
      const fns = [];
      while (!end()) {
        const c = src[i];
        if (c === '*') {
          css += c;
          i++;
        } else if (c === '#' || c === '.') {
          i++;
          const name = ident();
          if (!name) throw pqNo('unexpected ' + c);
          css += c + name;
        } else if (c === '[') {
          css += skip();
        } else if (c === ':') {
          if (src[i + 1] === ':') throw pqNo('a pseudo-element is no selector');
          const [name, after] = pseudoAt(src, i);
          if (!name || PQ_NOT_HERE.has(name)) throw pqNo('not matched here: :' + name);
          const source = src.slice(i, after);
          i = after;
          if (src[i] === '(') {
            if (PQ_OWN.has(name)) {
              i++;
              fns.push({name, args: args()});
              ws();
              if (src[i] !== ')') throw pqNo('unexpected token');
              i++;
            } else {
              css += ':' + name + skip();
            }
          } else if (PQ_OWN.has(name)) {
            fns.push({name, args: []});
          } else {
            css += source;
          }
        } else if (/[-\w\\]/.test(c) || src.charCodeAt(i) > 0x7f) {
          css += ident();
        } else {
          throw pqNo('unexpected token');
        }
      }
      if (!css && !fns.length) throw pqNo('unexpected token');
      // A part the browser cannot parse is no selector: refused.
      if (css) probe.querySelector(css);
      return {css: css || undefined, fns};
    };
    const complex = () => {
      const simples = [];
      ws();
      if (combinator()) simples.push({sel: {css: undefined, fns: [{name: 'scope', args: []}]}, comb: ''});
      else simples.push({sel: simple(), comb: ''});
      for (;;) {
        ws();
        if (combinator()) {
          simples[simples.length - 1].comb = src[i++];
          ws();
        } else if (i >= src.length || src[i] === ',' || src[i] === ')') {
          break;
        }
        simples.push({sel: simple(), comb: ''});
      }
      return {simples};
    };
    const list = args();
    if (i < src.length || list.some(a => typeof a !== 'object')) throw pqNo('unexpected token');
    pqCheck(list);
    pqParsed.set(given, list);
    return list;
  };
  // Every function in parsed CSS, however deep, given the arguments its
  // engine takes, checked before any element is matched: one matched only
  // once some element reaches it (in a part after one that matched
  // nothing, or a :has() of no element) is refused all the same.
  const PQ_ARGS = {
    is: a => pqList(a), where: a => pqList(a), has: a => pqList(a),
    not: a => pqList(a), light: a => pqList(a),
    scope: a => { if (a.length) throw pqNo(':scope takes no argument'); },
    visible: a => { if (a.length) throw pqNo(':visible takes no argument'); },
    text: a => pqString(a), 'text-is': a => pqString(a), 'has-text': a => pqString(a),
    'text-matches': a => {
      if (!a.length || a.length > 2 || a.some(x => typeof x !== 'string')) {
        throw pqNo(':text-matches takes a regex and its flags');
      }
      new RegExp(a[0], a.length === 2 ? a[1] : undefined);
    },
  };
  const pqCheck = list => {
    for (const c of list) {
      for (const {sel} of c.simples) {
        for (const f of sel.fns) {
          PQ_ARGS[f.name](f.args);
          pqCheck(f.args.filter(x => typeof x === 'object'));
        }
      }
    }
  };
  const pqScoped = s => s.simples.some(x => x.sel.fns.some(f => f.name === 'scope'));
  const pqWiden = cx => {
    if (cx.scope.nodeType !== 1) return cx;
    const scope = pqHost(cx.scope);
    return scope ? {...cx, scope, origin: cx.origin || cx.scope} : cx;
  };
  const pqList = a => {
    if (!a.length || a.some(s => typeof s !== 'object')) throw pqNo('a selector list is wanted');
    return a;
  };
  const pqString = a => {
    if (a.length !== 1 || typeof a[0] !== 'string') throw pqNo('a single string is wanted');
    return a[0];
  };
  const pqIs = {
    matches: (el, a, cx) => pqList(a).some(s => pqMatches(el, s, cx)),
    query: (cx, a) => {
      let els = [];
      for (const s of pqList(a)) els = els.concat(pqQuery(cx, s));
      return a.length === 1 ? els : pqSort(els);
    },
  };
  const PQ_ENGINES = {
    is: pqIs,
    where: pqIs,
    has: {matches: (el, a, cx) => pqQuery({...cx, scope: el}, pqList(a)).length > 0},
    scope: {
      matches: (el, a, cx) => {
        if (a.length) throw pqNo(':scope takes no argument');
        const at = cx.origin || cx.scope;
        return at.nodeType === 9 ? el === at.documentElement : el === at;
      },
      query: (cx, a) => {
        if (a.length) throw pqNo(':scope takes no argument');
        const at = cx.origin || cx.scope;
        if (at.nodeType === 9) return at.documentElement ? [at.documentElement] : [];
        return at.nodeType === 1 ? [at] : [];
      },
    },
    not: {matches: (el, a, cx) => !pqMatches(el, pqList(a), cx)},
    light: {
      query: (cx, a) => pqQuery({...cx, pierce: false}, pqList(a)),
      matches: (el, a, cx) => pqMatches(el, pqList(a), {...cx, pierce: false}),
    },
    visible: {
      matches: (el, a) => {
        if (a.length) throw pqNo(':visible takes no argument');
        return pqVisible(el);
      },
    },
    text: {
      matches: (el, a) => {
        const want = pqNorm(pqString(a)).toLowerCase();
        pqAsked = true;
        return pqTextOf(el, t => t.normalized.toLowerCase().includes(want)) === 'self';
      },
    },
    'text-is': {
      matches: (el, a) => {
        const want = pqNorm(pqString(a));
        pqAsked = true;
        return pqTextOf(el, pqStrict(want)) !== 'none';
      },
    },
    'text-matches': {
      matches: (el, a) => {
        if (!a.length || a.length > 2 || a.some(x => typeof x !== 'string')) {
          throw pqNo(':text-matches takes a regex and its flags');
        }
        const re = new RegExp(a[0], a.length === 2 ? a[1] : undefined);
        pqAsked = true;
        return pqTextOf(el, t => re.test(t.full)) === 'self';
      },
    },
    'has-text': {
      matches: (el, a) => {
        const want = pqNorm(pqString(a)).toLowerCase();
        pqAsked = true;
        return !pqSkip(el) && pqText(el).normalized.toLowerCase().includes(want);
      },
    },
  };
  const pqEngineMatches = (f, el, cx) => {
    const e = PQ_ENGINES[f.name];
    return e.matches ? e.matches(el, f.args, cx) : e.query(cx, f.args).includes(el);
  };
  const pqEngineQuery = (f, cx) => {
    const e = PQ_ENGINES[f.name];
    return e.query ? e.query(cx, f.args)
      : pqCSS(cx, '*').filter(el => e.matches(el, f.args, cx));
  };
  const pqSimple = (el, s, cx) => el !== cx.scope && (!s.css || el.matches(s.css))
    && s.fns.every(f => pqEngineMatches(f, el, cx));
  const pqQuerySimple = (cx, s) => {
    if (!s.fns.length) return pqCSS(cx, s.css || '*');
    const css = s.css === '*' ? undefined : s.css;
    let els, first = -1;
    if (css !== undefined) {
      els = pqCSS(cx, css);
    } else {
      first = s.fns.findIndex(f => PQ_ENGINES[f.name].query);
      if (first === -1) first = 0;
      els = pqEngineQuery(s.fns[first], cx);
    }
    for (const queryOnly of [false, true]) {
      s.fns.forEach((f, k) => {
        if (k !== first && !PQ_ENGINES[f.name].matches === queryOnly) {
          els = els.filter(el => pqEngineMatches(f, el, cx));
        }
      });
    }
    return els;
  };
  const pqParents = (el, c, at, cx) => {
    if (at < 0) return true;
    const {sel, comb} = c.simples[at];
    if (comb === '>' || comb === '+') {
      const p = comb === '>' ? pqParent(el, cx) : pqPrev(el, cx);
      return !!p && pqSimple(p, sel, cx) && pqParents(p, c, at - 1, cx);
    }
    const step = comb === '~' ? pqPrev : pqParent;
    for (let p = step(el, cx); p; p = step(p, cx)) {
      if (pqSimple(p, sel, cx)) {
        if (pqParents(p, c, at - 1, cx)) return true;
        if (c.simples[at - 1].comb === comb) break;
      }
    }
    return false;
  };
  const pqMatches = (el, s, cx) => {
    if (Array.isArray(s)) return pqIs.matches(el, s, cx);
    if (pqScoped(s)) cx = pqWiden(cx);
    const last = s.simples.length - 1;
    return pqSimple(el, s.simples[last].sel, cx) && pqParents(el, s, last - 1, cx);
  };
  const pqQuery = (cx, s) => {
    if (Array.isArray(s)) return pqIs.query(cx, s);
    if (pqScoped(s)) cx = pqWiden(cx);
    const last = s.simples.length - 1;
    return pqQuerySimple(cx, s.simples[last].sel).filter(el => pqParents(el, s, last - 1, cx));
  };
  // A selector's >> parts as Playwright's parseSelectorString splits them.
  const pqParts = selector => {
    const parts = [];
    let index = 0, start = 0, quote = null;
    const append = () => {
      const part = selector.substring(start, index).trim();
      const eq = part.indexOf('=');
      let name, body;
      if (eq !== -1 && /^[a-zA-Z_0-9-+:*]+$/.test(part.substring(0, eq).trim())) {
        name = part.substring(0, eq).trim();
        body = part.substring(eq + 1);
      } else if (part.length > 1 && (part[0] === '"' || part[0] === "'")
          && part[part.length - 1] === part[0]) {
        name = 'text';
        body = part;
      } else if (/^\(*\/\//.test(part) || part.startsWith('..')) {
        name = 'xpath';
        body = part;
      } else {
        name = 'css';
        body = part;
      }
      if (name[0] === '*') throw pqNo('a capture is not matched here');
      parts.push([name, body]);
    };
    if (!selector.includes('>>')) {
      index = selector.length;
      append();
      return parts;
    }
    const textQuote = () => {
      const m = selector.substring(start, index).match(/^\s*text\s*=(.*)$/);
      return !!m && !!m[1];
    };
    while (index < selector.length) {
      const c = selector[index];
      if (c === '\\' && index + 1 < selector.length) {
        index += 2;
      } else if (c === quote) {
        quote = null;
        index++;
      } else if (!quote && (c === '"' || c === "'" || c === '`') && !textQuote()) {
        quote = c;
        index++;
      } else if (!quote && c === '>' && selector[index + 1] === '>') {
        append();
        index += 2;
        start = index;
      } else {
        index++;
      }
    }
    append();
    return parts;
  };
  const pqTextEngine = (root, body, pierce, internal) => {
    const {matcher, kind} = pqTextMatcher(body, internal);
    pqAsked = true;
    const out = [];
    let missed = null;
    const add = el => {
      if (kind === 'lax' && missed && missed.contains(el)) return;
      const m = pqTextOf(el, matcher);
      if (m === 'none') missed = el;
      if (m === 'self' || (m === 'selfAndChildren' && kind === 'strict' && !internal)) {
        out.push(el);
      }
    };
    if (root.nodeType === 1) add(root);
    for (const el of pqCSS({scope: root, pierce}, '*')) add(el);
    return out;
  };
  const pqEngine = (name, body, root) => {
    if (name === 'css' || name === 'css:light') {
      return pqQuery({scope: root, pierce: name === 'css'}, pqCss(body));
    }
    if (name === 'text' || name === 'text:light' || name === 'internal:text') {
      return pqTextEngine(root, body, name !== 'text:light', name === 'internal:text');
    }
    const attr = /^(id|data-testid|data-test-id|data-test)(:light)?$/.exec(name);
    if (attr) {
      const css = `[${attr[1]}=${JSON.stringify(body)}]`;
      probe.querySelector(css);
      return pqQuery({scope: root, pierce: !attr[2]},
        [{simples: [{sel: {css, fns: []}, comb: ''}]}]);
    }
    throw pqNo('the ' + name + ' engine is not matched here');
  };
  // A part checked whole before any part is matched: an engine not
  // matched here, or a body it refuses, after a part that matched nothing
  // is refused all the same, never read as no element.
  const PQ_REFUSED = new Set("""
    + json.dumps(sorted(_PW_REFUSED_ENGINES))
    + r""");
  // (A bad text= regex throws the browser's own SyntaxError: refused too.)
  const pqValid = (name, body) => {
    if (PQ_REFUSED.has(name)) {
      throw pqNo('the ' + name + ' engine is refused by this Playwright');
    } else if (name === 'nth') {
      const n = Number(body);
      if (!body.trim() || !Number.isInteger(n)) throw pqNo('nth= takes a whole number');
    } else if (name === 'css' || name === 'css:light') {
      pqCss(body);
    } else if (name === 'text' || name === 'text:light' || name === 'internal:text') {
      pqTextMatcher(body, name === 'internal:text');
    } else if (/^(id|data-testid|data-test-id|data-test)(:light)?$/.test(name)) {
      probe.querySelector(`[${name.split(':')[0]}=${JSON.stringify(body)}]`);
    } else if (name !== 'visible') {
      throw pqNo('the ' + name + ' engine is not matched here');
    }
  };
  // Every element a selector matches, in Playwright's order.
  const pqAll = raw => {
    let roots = [document];
    const parts = pqParts(raw);
    for (const [name, body] of parts) pqValid(name, body);
    for (const [name, body] of parts) {
      if (name === 'nth') {
        const n = Number(body);
        roots = roots.slice(n === -1 ? roots.length - 1 : n,
          n === -1 ? roots.length : n + 1);
      } else if (name === 'visible') {
        roots = roots.filter(r => r.nodeType === 1 && pqVisible(r) === (body === 'true'));
      } else {
        const next = new Set();
        for (const r of roots) for (const el of pqEngine(name, body, r)) next.add(el);
        roots = [...next];
      }
    }
    return roots.filter(r => r.nodeType === 1);
  };
"""
)


#: What the page shows, found the way a person sees it, for the scripts
#: below. ``shown`` is an element on screen (``display: contents`` included:
#: it has no box of its own but its children may); ``textShown`` a text node
#: that renders. Neither counts under an ancestor at opacity 0 (through the
#: slot it renders in and across shadow hosts). ``renderedText`` is the text
#: an element shows: its rendered text nodes through open shadow roots and
#: ``display: contents`` elements, the values of fields shown (a password's
#: never), and ``::before``/``::after`` content. ``enabled`` takes the
#: nearest ``aria-disabled`` up the flat tree (through the slot an element
#: renders in), so ``aria-disabled="false"`` on a
#: button overrides a ``"true"`` above it. ``matching`` finds a CSS selector
#: (a ``css=`` prefix is allowed) through open shadow roots: ``#item #title``
#: and ``:is(#item #title)`` match a title in the item's shadow root. A
#: selector CSS cannot parse, ``:has()`` or a ``:not()`` with a combinator
#: (which the browser's own match would never take across a shadow root)
#: is matched by :data:`_PW_QUERY_JS` instead, as Playwright matches it, in
#: the same task; one that cannot match either throws: the caller halts
#: rather than read nothing.
_LOOK_JS = (
    _BODY_CLIPS_JS
    + _FILTER_HIDES_JS
    + _INK_JS
    + _HOLDS_FIXED_JS
    + _ROLE_JS
    + _QUAD_JS
    + """
  const parentOf = n => domParentElement(n) || domHost(domParentNode(n)) || null;
  const flatParent = n => domFlatUp(n);
  // checkVisibility walks the boxes a node renders in as layout does,
  // through a slot in a closed shadow root too, out of reach of the walk:
  // asked of the nearest element with a box (display: contents has none).
  // An opacity(0) filter hides a box at opacity 1, as it hides a control;
  // a url() filter may hide or show it: Unreadable, never guessed. A node
  // slotted into a closed shadow root's hidden box, which no walk here
  // reaches, is one the kernel marked (closedHidden), as is everything in
  // it; one slotted under a closed root's url() filter (closedUnknown) is
  // Unreadable.
  const closedHidden = document[Symbol.for('"""
    + _CLOSED_HIDDEN_KEY
    + """')];
  const closedUnknown = document[Symbol.for('"""
    + _CLOSED_UNKNOWN_KEY
    + """')];
  const closedMark = e => {
    if (closedHidden && closedHidden.has(e)) return true;
    if (closedUnknown && closedUnknown.has(e)) {
      throw new Unreadable('url() filter in a closed shadow root');
    }
    return false;
  };
  const faded = n => {
    if (closedMark(n)) return true;
    const start = n.nodeType === 1 ? n : flatParent(n);
    for (let e = start; e; e = flatParent(e)) {
      if (closedMark(e)) return true;
      const s = getComputedStyle(e);
      if (s.display === 'contents') continue;
      if (filterUnknown(s.filter)) throw new Unreadable('url() filter');
      if (parseFloat(s.opacity) <= 0 || filterZero(s.filter)) return true;
    }
    let box = start;
    while (box && getComputedStyle(box).display === 'contents') box = flatParent(box);
    return !!box && !!box.checkVisibility && !box.checkVisibility({checkOpacity: true});
  };
  const boxed = el => {
    let e = el;
    while (e && getComputedStyle(e).display === 'contents') e = flatParent(e);
    return e;
  };
  // Laid out at all: no display:none above it, no content-visibility:hidden.
  // Its visibility is read apart, on the element a text renders in: a
  // descendant (a slot) may set it back to visible.
  const visibleBox = el => !el || !el.checkVisibility || el.checkVisibility();
  const undisplayed = n => {
    for (let e = flatParent(n); e; e = flatParent(e)) {
      if (getComputedStyle(e).display === 'none') return true;
    }
    return false;
  };
  // A node's children as rendered: a shadow host shows its shadow root, a
  // slot what is assigned to it (or else its own children).
  const flatKids = node => {
    if (node.shadowRoot) return [...node.shadowRoot.childNodes];
    if (node.localName === 'slot') {
      const assigned = node.assignedNodes({flatten: true});
      if (assigned.length) return assigned;
    }
    return [...node.childNodes];
  };
  const CLIPS = new Set(['hidden', 'clip', 'scroll', 'auto']);
  // Whether some of rect, a box of node (a text node or an element), is
  // left once every flat-tree ancestor that clips it has cut it to its
  // padding box: overflow-x cuts left and right, overflow-y top and bottom,
  // each alone, so a row of no height whose overflow-y is visible still
  // shows a label below it; paint containment cuts both, whatever its
  // overflow; a turned or skewed box cuts to its padding box as shown
  // (paddingQuad), as a press is aimed, on the axes it clips. Only an ancestor holding the node's box clips
  // it: a positioned box escapes static ancestors (a fixed one all but a
  // transformed or contained one), and an inline box clips nothing. The
  // root clips only as the viewport, which counts as shown, unless it has
  // paint containment, and the body too unless it clips as its own box
  // (bodyClips()). The
  // padding box is taken on screen: a scaled ancestor's client box scaled
  // as its border box is, and a reflected one's (scaleX(-1), on it or on
  // any box around it) insets taken from the side they show on. Where
  // text-overflow draws an ellipsis, ``ells`` on the result holds each such
  // box: a line of it that overflows its content box ends in the ellipsis,
  // drawn at that box's end edge (inside the end padding), and keeps only
  // the characters that end, whole, before it (``ellipsized``).
  const flips = s => {
    let m = new DOMMatrix(s.transform === 'none' ? undefined : s.transform);
    if (s.scale !== 'none') {
      const [x, y = x] = s.scale.split(/\\s+/).map(parseFloat);
      m = new DOMMatrix().scale(x, y).multiply(m);
    }
    if (/^-?[\\d.]+(deg|rad|grad|turn)$/.test(s.rotate)) {
      m = new DOMMatrix(`rotate(${s.rotate})`).multiply(m);
    }
    return [m.a < 0, m.d < 0];
  };
  // Whether el shows reflected across, and down: by its own transform and
  // every box's around it, two reflections undoing each other.
  const reflected = new Map();
  const flipped = el => {
    if (!el || el.nodeType !== 1) return [false, false];
    if (!reflected.has(el)) {
      const s = getComputedStyle(el);
      const [px, py] = flipped(flatParent(el));
      // A plain inline box (not atomic) takes no transform.
      const [fx, fy] = s.display === 'contents' || s.display === 'inline'
        ? [false, false] : flips(s);
      reflected.set(el, [px !== fx, py !== fy]);
    }
    return reflected.get(el);
  };
  // The ellipsis' width as layout sets it: in 1/64 px, rounded up, and
  // 1/64 px more, so a character it may cover is never taken as shown.
  const ellipsisWidth = s => {
    const ctx = document.createElement('canvas').getContext('2d');
    ctx.font = s.font;
    const w = ctx.measureText(s.textOverflow === 'ellipsis' ? '\\u2026' : '').width;
    return (Math.ceil(w * 64) + 1) / 64;
  };
  // With inside, node's own box clips too (for text rendered in it: its
  // ::before or ::after). ``from``, when given, is how the box clipped is
  // positioned (generated text set absolutely), in place of node's own.
  const clipBox = (node, inside = false, from = null) => {
    let [l, t, r, b] = [-Infinity, -Infinity, Infinity, Infinity];
    const ells = [], quads = [];
    // Slotted into a closed shadow root, or in a node that is: the boxes
    // around its slot, which no walk from it reaches, cut it as found
    // there (closedClips), a turned one as its quad.
    const held = closedClips && closedClips.get(node);
    if (held && held.clip) {
      [l, t, r, b] = [Math.max(l, held.clip[0]), Math.max(t, held.clip[1]),
        Math.min(r, held.clip[2]), Math.min(b, held.clip[3])];
      quads.push(...held.quads);
      ells.push(...(held.ells || []));
    }
    let pos = from
      || (node.nodeType === 1 && !inside ? getComputedStyle(node).position : 'static');
    const bodyOwn = bodyClips(), root = document.documentElement;
    const rootOwn = !!root && paints(getComputedStyle(root));
    for (let a = inside ? node : flatParent(node); a && (a !== document.body
         || bodyOwn) && (a !== root || rootOwn); a = flatParent(a)) {
      const s = getComputedStyle(a);
      if (s.display === 'contents') continue;
      if (pos === 'fixed' && !holdsFixed(s)) continue;
      if (pos === 'absolute' && !holdsAbsolute(s)) continue;
      pos = s.position;
      if (s.display === 'inline') continue;
      // The root's overflow is the viewport's: it clips as its own box only
      // under paint containment.
      const paint = paints(s), own = a !== root;
      const [cx, cy] = [paint || (own && CLIPS.has(s.overflowX)),
        paint || (own && CLIPS.has(s.overflowY))];
      if (!cx && !cy) continue;
      const box = a.getBoundingClientRect();
      // Turned or skewed: cut to its padding box as shown (paddingQuad), as
      // a press is aimed, the bounds here and each box tried against it
      // (within); clipped one way only, to the strip of it on that axis.
      const quad = !facing(a) ? paddingQuad(a, s, box, cx, cy) : null;
      if (quad) {
        quads.push(quad);
        const us = quad.map(p => p[0]), vs = quad.map(p => p[1]);
        l = Math.max(l, us.length ? Math.min(...us) : Infinity);
        r = Math.min(r, us.length ? Math.max(...us) : -Infinity);
        t = Math.max(t, vs.length ? Math.min(...vs) : Infinity);
        b = Math.min(b, vs.length ? Math.max(...vs) : -Infinity);
        continue;
      }
      const sx = Math.abs(box.width - a.offsetWidth) > 1 ? box.width / a.offsetWidth : 1;
      const sy = Math.abs(box.height - a.offsetHeight) > 1 ? box.height / a.offsetHeight : 1;
      const [fx, fy] = flipped(a);
      // The padding box's insets from the border box's fractional edges
      // (client sizes are whole pixels): each side's border, and any
      // scrollbar there, swapped on screen where the box is reflected.
      const inset = (side, whole) => {
        const border = parseFloat(s[`border${side}Width`]) || 0;
        return border + Math.max(0, whole - Math.round(border));
      };
      let [il, ir] = [inset('Left', a.clientLeft),
        inset('Right', a.offsetWidth - a.clientLeft - a.clientWidth)];
      let [it, ib] = [inset('Top', a.clientTop),
        inset('Bottom', a.offsetHeight - a.clientTop - a.clientHeight)];
      if (fx) [il, ir] = [ir, il];
      if (fy) [it, ib] = [ib, it];
      if (cx) {
        const [from, to] = [box.left + il * sx, box.right - ir * sx];
        if (CLIPS.has(s.overflowX) && s.textOverflow !== 'clip') {
          // Whether a line overflows is measured in fractions of a pixel
          // (``ellipsized``): whole-pixel scroll and client widths can be
          // equal with the last character under the ellipsis. The content
          // box's end edge on screen: the end padding in from the padding
          // box's, on the side the end shows on.
          const rtl = s.direction === 'rtl', leftward = rtl !== fx;
          const pad = parseFloat(rtl ? s.paddingLeft : s.paddingRight) || 0;
          ells.push({box: a, leftward, width: ellipsisWidth(s) * sx,
            edge: leftward ? from + pad * sx : to - pad * sx});
        }
        l = Math.max(l, from);
        r = Math.min(r, to);
      }
      if (cy) {
        t = Math.max(t, box.top + it * sy);
        b = Math.min(b, box.bottom - ib * sy);
      }
    }
    return Object.assign([l, t, r, b], {ells, quads});
  };
  // Whether some of rect is left inside clip, a clipBox: inside its bounds,
  // and, in a turned clip, more than a quarter pixel of it inside its quads.
  const within = (rect, clip) => {
    const [l, t, r, b] = clip;
    const x0 = Math.max(l, rect.left), x1 = Math.min(r, rect.right);
    const y0 = Math.max(t, rect.top), y1 = Math.min(b, rect.bottom);
    if (x1 <= x0 || y1 <= y0) return false;
    if (!clip.quads || !clip.quads.length) return true;
    const P = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]];
    return shownArea(P, clip.quads, clip) > 0.25;
  };
  // Whether an ellipsis of clip covers rect, a character's box: its line
  // (any box of the ellipsis' box's content level with it, rect included)
  // overflows the content box's end edge by more than layout's 1/64 px,
  // and the character does not end, whole, the ellipsis' width before that
  // edge. A line that fits shows whole: only one that overflows ends in the
  // ellipsis. ::before/::after text on a line, which no Range measures,
  // leaves where it ends unknown: Unreadable.
  const ellipsized = (rect, clip) => clip.ells.some(e => {
    const past = q => (e.leftward ? e.edge - q.left : q.right - e.edge) > 0.02;
    if (e.generated) throw new Unreadable('ellipsis after generated text');
    if (!e.lines) {
      if (generatedIn(e.box)) throw new Unreadable('ellipsis after generated text');
      // Its lines as rendered, through slots: text slotted into the box
      // from outside its shadow root ("Rivera,AnaLong" in a 10ch box)
      // is on them, as no Range over the box's own nodes has it.
      const range = document.createRange(), lines = [];
      for (const el of renderedIn(e.box)) {
        if (el !== e.box) lines.push(...el.getClientRects());
        for (const c of flatKids(el)) {
          if (c.nodeType !== 3) continue;
          range.selectNodeContents(c);
          lines.push(...range.getClientRects());
        }
      }
      e.lines = lines.filter(q => q.width || q.height);
    }
    const mid = (rect.top + rect.bottom) / 2;
    if (!past(rect) && !e.lines.some(q => q.top <= mid && mid <= q.bottom && past(q))) {
      return false;
    }
    return (e.leftward ? e.edge - (rect.left - e.width) : rect.right + e.width - e.edge) > 0.01;
  });
  // Whether some of character ch of text node n, its box on screen rect
  // (the bounds of the glyph as shown), is left inside clip: in a turned
  // clip, more than a quarter pixel of the glyph's own box as shown (its
  // size in its font, taken through the transforms it renders under, about
  // rect's middle, where an affine map keeps it), not of rect, inside the
  // clip's bounds and quads.
  const charWithin = (rect, clip, n, ch) => {
    if (!clip.quads || !clip.quads.length) return within(rect, clip);
    const el = flatParent(n), m = el && linear(el);
    if (!m) return within(rect, clip);
    const s = getComputedStyle(el);
    const ctx = document.createElement('canvas').getContext('2d');
    ctx.font = s.font;
    const mt = ctx.measureText(ch);
    const w = mt.width + (parseFloat(s.letterSpacing) || 0);
    const h = (mt.fontBoundingBoxAscent || 0) + (mt.fontBoundingBoxDescent || 0)
      || parseFloat(s.fontSize) || 0;
    const mx = (rect.left + rect.right) / 2, my = (rect.top + rect.bottom) / 2;
    const P = [[-w, -h], [w, -h], [w, h], [-w, h]].map(([u, v]) => [
      mx + (m.a * u + m.c * v) / 2, my + (m.b * u + m.d * v) / 2]);
    return shownArea(P, clip.quads, clip) > 0.25;
  };
  const showsBox = (node, rects) => {
    const clip = clipBox(node);
    return [...rects].some(r => within(r, clip));
  };
  // A text node takes its style from the element it renders in: the slot
  // it is assigned to, else its parent. Visibility is inherited down that
  // flat tree (and a child may set it back to visible), so the computed
  // value there is the one that counts, never an ancestor's.
  const textShown = n => {
    const el = flatParent(n);
    if (!el || getComputedStyle(el).visibility !== 'visible') return false;
    const box = boxed(el);
    if (!box || !visibleBox(box) || faded(n) || undisplayed(n)) return false;
    const range = document.createRange();
    range.selectNodeContents(n);
    return showsBox(n, range.getClientRects());
  };
  // The first of cuts (line boxes, one band each across the lines, as a
  // text node's wrapped lines lie) holding point x, y, -1 for none: the
  // bands sorted once along the block axis (down the page, across it in
  // vertical text), each point a binary search, so a read of text wrapped
  // onto n lines is O(chars log n), never a look at every line a character.
  const cutFinder = (n, cuts) => {
    const el = flatParent(n);
    const vertical = !!el && el.nodeType === 1
      && /^(vertical|sideways)-/.test(getComputedStyle(el).writingMode);
    const lo = c => (vertical ? c.left : c.top), hi = c => (vertical ? c.right : c.bottom);
    const order = cuts.map((c, k) => k).sort((a, b) => lo(cuts[a]) - lo(cuts[b]) || a - b);
    const his = [];
    for (const k of order) {
      his.push(Math.max(his.length ? his[his.length - 1] : -Infinity, hi(cuts[k])));
    }
    return (x, y) => {
      const v = vertical ? x : y;
      let a = 0, b = order.length;
      while (a < b) {
        const m = (a + b) >> 1;
        if (his[m] < v) a = m + 1;
        else b = m;
      }
      let best = -1;
      for (let j = a; j < order.length && lo(cuts[order[j]]) <= v; j++) {
        const c = cuts[order[j]];
        if (x >= c.left && x <= c.right && y >= c.top && y <= c.bottom
            && (best < 0 || order[j] < best)) best = order[j];
      }
      return best;
    };
  };
  // The part of a shown text node left inside its clip: all of it when no
  // clip cuts its box, else each character with some of its box inside
  // (spacing kept, for the words around it).
  // With cuts (line boxes of n's wrapped text that something shown sets
  // apart from the line before: painted), a \\u0000 before the first
  // character set on each: "No " and "rows" wrapped about a float
  // "Pending" read "No \\u0000rows". Each character is looked at alone,
  // and a range's boxes cost Chromium every line of n's block: with
  // whole, a caller that resolves the cuts itself (lazy) takes n's text
  // uncut, told so.
  const shownText = (n, cuts = null, lazy = null) => {
    if (!textShown(n)) return '';
    const clip = clipBox(n), range = document.createRange();
    range.selectNodeContents(n);
    const [l, t, r, b] = clip;
    const whole = !clip.ells.length && !clip.quads.length
        && [...range.getClientRects()].every(x => x.left >= l
        && x.right <= r && x.top >= t && x.bottom <= b);
    if (whole && !cuts) return n.data;
    if (whole && lazy) {
      lazy();
      return n.data;
    }
    const cutAt = cuts ? cutFinder(n, cuts) : null;
    let out = '', at = 0, cut = -1;
    for (const ch of n.data) {
      range.setStart(n, at);
      range.setEnd(n, at + ch.length);
      at += ch.length;
      const rs = [...range.getClientRects()];
      let k = -1;
      if (cutAt) {
        for (const x of rs) {
          const j = x.width > 0 ? cutAt((x.left + x.right) / 2, (x.top + x.bottom) / 2) : -1;
          if (j >= 0 && (k < 0 || j < k)) k = j;
        }
      }
      if (k > cut) {
        out += '\\u0000';
        cut = k;
      }
      if (whole || /\\s/.test(ch) || rs.some(x => charWithin(x, clip, n, ch)
          && !ellipsized(x, clip))) out += ch;
    }
    return out;
  };
  // An element's own box shows: visible, of a size, not clipped away.
  const ownBoxShown = el => {
    const s = getComputedStyle(el);
    return s.display !== 'contents' && s.visibility === 'visible'
      && visibleBox(el) && showsBox(el, el.getClientRects());
  };
  // An element paints something on screen: its own box, or, when that is
  // of no size, clipped away, hidden or absent (display: contents), a
  // descendant overflowing it or set back to visible, or its ::before/
  // ::after text or a list item's marker text (generatedShows()), which
  // overflows a box of no size as a child would. With no box, that text
  // renders in the box it would be in.
  const shown = el => {
    if (!el.isConnected || faded(el)) return false;
    const contents = getComputedStyle(el).display === 'contents';
    if (!contents && !visibleBox(el)) return false;
    if (ownBoxShown(el)) return true;
    if (flatKids(el).some(c => c.nodeType === 1 ? shown(c)
      : c.nodeType === 3 && textShown(c))) return true;
    // Its generated text renders inside every clip around it that holds it
    // (its own box's too, when it has one, unless the text is set absolutely
    // or fixed out of it): none shows in a clip cut down to no width or no
    // height.
    const box = contents ? boxed(el) : el;
    if (!box || !visibleBox(box)) return false;
    const marked = getComputedStyle(el).display.includes('list-item');
    return ['::before', '::after', ...(marked ? ['::marker'] : [])].some(which => {
      const pos = getComputedStyle(el, which).position;
      const [l, t, r, b] = clipBox(el, !contents, pos);
      return r > l && b > t && generatedShows(el, which);
    });
  };
  const INTERACTIVE_TAGS = 'button, a, input, select, textarea, [tabindex]';
  const interactive = (e, row) => e.matches(INTERACTIVE_TAGS) || roleControl(e, row);
  // A label of a form control: pressing it presses the control (a
  // checkbox's label toggles it), so it is a control, never the row.
  const formLabel = e => e.localName === 'label' && !!e.control;
  // Where a person clicks a shown element, as [element, x, y, hit, chain],
  // hit the element hit there and chain the elements from it up to the
  // row, taken together: its own box, else what of it shows (a row of no
  // height whose label overflows it), in its order: a descendant's box or
  // its own text, a point on either (FAN, not only the middle), a control
  // in it (Preview) only when nothing else shows, a form control's label
  // never. A point counts only where the element itself is hit, and,
  // but for a control, under no control of the row (a Preview button inside
  // a plain span): a box whose middle is a control is looked into, for its
  // text or a box beside the control ("<span><button>Preview</button> Note
  // 2</span>"). The row is first brought to the middle of the viewport,
  // where a point on it can be hit. Null for none.
  // Points pointOn passes over first: ones DevTools found on a control
  // inside a closed shadow root.
  let skipLeft = 0;
  const clickTarget = (row, skip = 0) => {
    skipLeft = skip;
    let e = row;
    while (e && getComputedStyle(e).display === 'contents') {
      e = [...flatKids(e)].find(c => c.nodeType === 1 && c.getClientRects().length);
    }
    if (e) e.scrollIntoView({block: 'center', inline: 'center'});
    return clickIn(row, row, false) || clickIn(row, row, true);
  };
  // The element hit at x, y, through open shadow roots.
  const hitAt = (x, y) => {
    let hit = document.elementFromPoint(x, y);
    while (hit && hit.shadowRoot) {
      const inner = hit.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === hit) break;
      hit = inner;
    }
    return hit;
  };
  // The row itself, or a box around it, may be the label too.
  const hits = (row, el, hit, controls) => {
    let mine = false;
    for (let e = hit; e; e = flatParent(e)) {
      if (e === el) mine = true;
      if (e === row) {
        for (let a = row; a; a = flatParent(a)) if (formLabel(a)) return false;
        return mine;
      }
      if (formLabel(e) || (!controls && interactive(e, row))) return false;
    }
    return false;
  };
  const chainTo = (hit, row) => {
    const out = [];
    for (let e = hit; e; e = flatParent(e)) {
      out.push(e);
      if (e === row) return out;
    }
    return null;
  };
  // A point on each part of node's rects left inside its clip and the
  // viewport (FAN, the middle first: a badge may cover it), where it is
  // hit, and the element hit there; null for none.
  const pointOn = (row, el, node, rects, controls) => {
    const clip = clipBox(node), [l, t, r, b] = clip;
    for (const x of rects) {
      if (!within(x, clip)) continue;
      const x0 = Math.max(l, x.left, 0), y0 = Math.max(t, x.top, 0);
      const w = Math.min(r, x.right, innerWidth) - x0;
      const h = Math.min(b, x.bottom, innerHeight) - y0;
      if (w <= 0 || h <= 0) continue;
      for (const [fx, fy] of FAN) {
        const px = x0 + w * fx, py = y0 + h * fy;
        if (clip.quads.length && !inQuads(clip.quads, px, py)) continue;
        const hit = hitAt(px, py);
        if (hits(row, el, hit, controls) && skipLeft-- <= 0) {
          return [el, px, py, hit, chainTo(hit, row)];
        }
      }
    }
    return null;
  };
  const clickIn = (row, el, controls) => {
    if (!shown(el)) return null;
    if (ownBoxShown(el)) {
      // The row's own box too only where that is the row, not a control in
      // it (a Preview button beside the label's text).
      const found = pointOn(row, el, el, el.getClientRects(), controls);
      if (found) return found;
    }
    for (const c of flatKids(el)) {
      if (c.nodeType === 1 && !formLabel(c) && (controls || !interactive(c, row))) {
        const found = clickIn(row, c, controls);
        if (found) return found;
      } else if (c.nodeType === 3 && !controls && textShown(c)) {
        const range = document.createRange();
        range.selectNodeContents(c);
        const found = pointOn(row, el, c, range.getClientRects(), controls);
        if (found) return found;
      }
    }
    return null;
  };
  const enabled = el => {
    if (el.matches(':disabled')) return false;
    for (let e = el; e; e = flatParent(e)) {
      const own = (e.getAttribute('aria-disabled') || '').toLowerCase();
      if (own === 'true' || own === 'false') return own === 'false';
    }
    return true;
  };
"""
    + _CONTENT_TEXT_JS
    + r"""
  // The language text renders in: the nearest lang attribute up the flat
  // tree, '' for none.
  const langOf = el => {
    for (let e = el; e; e = flatParent(e)) {
      if (e.nodeType === 1 && e.hasAttribute('lang')) return e.getAttribute('lang');
    }
    return '';
  };
  const cased = (text, upper, lang) => {
    try {
      return upper ? text.toLocaleUpperCase(lang || undefined)
        : text.toLocaleLowerCase(lang || undefined);
    } catch (e) {
      return upper ? text.toUpperCase() : text.toLowerCase();
    }
  };
  // A character after which a capitalized word starts: any but a letter,
  // digit, mark, connector ("a_b"), middle dot or soft hyphen, as Chromium
  // capitalizes ("micro-gram" shows "Micro-Gram"). An apostrophe goes on
  // with a word only right after a letter in the same text ("don't"), never
  // after a digit ("123'Ab"), another apostrophe ("A''B") or at its start
  // ("'Alpha"), and one ending the text before ("ab'<span>Cd").
  const IN_WORD = /[\p{L}\p{N}\p{M}\p{Pc}\p{Cf}\u00b7]/u;
  const LETTER = /[\p{L}\p{M}]/u;
  const APOSTROPHE = /['\u2019]/;
  // Text as CSS text-transform shows it, in its language (Turkish "iki"
  // shows "İKİ"). ``before`` is the character rendered just before it
  // (inline boxes included), '' for none.
  const transformed = (text, how, before, lang) => {
    if (how.includes('uppercase')) return cased(text, true, lang);
    if (how.includes('lowercase')) return cased(text, false, lang);
    if (how.includes('capitalize')) {
      let out = '', prev = '';
      let start = !before || APOSTROPHE.test(before) || !IN_WORD.test(before);
      for (const ch of text) {
        out += start && /\p{L}/u.test(ch) ? cased(ch, true, lang) : ch;
        start = APOSTROPHE.test(ch)
          ? !(prev ? LETTER.test(prev) : before && LETTER.test(before))
          : !IN_WORD.test(ch);
        prev = ch;
      }
      return out;
    }
    return text;
  };
  // Text as layout spaces it in style s: where white-space collapses
  // (normal, nowrap, pre-line), a run of spaces and tabs shows as one space,
  // word-spaced once ("In  Error" shows "In Error"); pre-line keeps its
  // line breaks, the others show one as a space.
  const collapsed = (text, s) => {
    const how = s.whiteSpaceCollapse;
    const lines = how ? how === 'preserve-breaks' : s.whiteSpace === 'pre-line';
    if (how ? !['collapse', 'preserve-breaks'].includes(how)
      : !['normal', 'nowrap', 'pre-line'].includes(s.whiteSpace)) return text;
    return lines ? text.replace(/[ \t]*\n[ \t]*/g, '\n').replace(/[ \t]+/g, ' ')
      : text.replace(/[ \t\n\r\f]+/g, ' ');
  };
  // Whether style s cuts or masks what it paints to a shape: a clip-path,
  // a mask (a mask-box image too), or clip.
  const masked = s => s.clipPath !== 'none' || [s.maskImage, s.webkitMaskImage,
    s.webkitMaskBoxImageSource, s.maskBorderSource,
    s.getPropertyValue('-webkit-mask-box-image-source'),
    s.getPropertyValue('mask-border-source')].some(v => v && v !== 'none')
    || (s.clip && s.clip !== 'auto');
  // Whether a box around el (el's own too, with inside) up to the root cuts
  // what renders in it: skips painting its content, masks it, contains it
  // in any way (body and root too), clips its overflow, or ends its lines
  // in an ellipsis. The root clips its overflow only as the viewport does,
  // and the body too unless it clips as its own box (bodyClips()), as
  // clipBox has them.
  const clipped = (el, inside) => {
    const bodyOwn = bodyClips();
    for (let a = inside ? el : flatParent(el); a; a = flatParent(a)) {
      const s = getComputedStyle(a);
      if ((s.contentVisibility && s.contentVisibility !== 'visible') || masked(s)
          || (s.contain && s.contain !== 'none')) {
        return true;
      }
      if (s.display === 'contents' || (a === document.body && !bodyOwn)
          || a === document.documentElement) continue;
      if (CLIPS.has(s.overflowX) || CLIPS.has(s.overflowY)
          || s.textOverflow === 'ellipsis') return true;
    }
    return false;
  };
  // No Range measures ::before/::after text, so where it renders is never
  // worked out here: it is read only where nothing can move, cut or hide
  // part of it. Its box (style ps) is static, in flow, untransformed, of a
  // readable font size, contains nothing, cuts or masks none of its own
  // text, and renders in a box that is no flex or grid container, under no
  // box up to the root that clips, masks or skips its content. Anything
  // else is Unreadable: the reader halts rather than guess what layout
  // shows.
  const plainGenerated = (el, ps) => {
    const host = getComputedStyle(el).display === 'contents' ? boxed(el) : el;
    return !host || ([ps.transform, ps.translate, ps.rotate, ps.scale]
      .every(v => !v || v === 'none')
      && ps.float === 'none' && ps.position === 'static'
      && parseFloat(ps.fontSize) >= 0.5
      && (!ps.contentVisibility || ps.contentVisibility === 'visible')
      && (!ps.contain || ps.contain === 'none')
      && !CLIPS.has(ps.overflowX) && !CLIPS.has(ps.overflowY)
      && ps.textOverflow !== 'ellipsis' && !masked(ps)
      && !/flex|grid/.test(getComputedStyle(host).display) && !clipped(host, true));
  };
  // Box and every element rendered in it, through the slots and open
  // shadow roots it renders.
  const renderedIn = box => {
    const out = [box];
    for (const c of flatKids(box)) if (c.nodeType === 1) out.push(...renderedIn(c));
    return out;
  };
  // Whether a ::before/::after box is laid out in box's lines (box's own,
  // or any element's rendered in it, in an open shadow root too): hidden or
  // not, in flow it takes room on its line, and where that line ends, for
  // an ellipsis, no Range measures (a space, or content "" sized by its
  // width, as much as any text). Set absolutely or fixed, it takes none:
  // hidden (or at opacity 0, its own or a box's around it), or with no
  // text (content "") and painting nothing (no size, or no background,
  // border or shadow), it puts nothing on the line or over it; an opaque
  // box over the text hides it.
  const generatedIn = box => renderedIn(box).some(el => {
    for (let e = el; e && e !== box; e = flatParent(e)) {
      if (getComputedStyle(e).display === 'none') return false;
    }
    return ['::before', '::after'].some(which => generatedCounts(el, which,
      () => faded(el)));
  });
"""
    + _PAINTS_JS
    + r"""
  // The text a pseudo-element (which) shows: its content, or, for a list
  // marker with none, its list-style-type string (content). Hidden, at
  // opacity 0 (or filtered to it) or not displayed, it shows none; under a
  // url() filter, which may hide or show it, Unreadable. For shows (is any text
  // painted?), plain spaces in a box that paints nothing show none,
  // wherever they are set.
  const pseudoText = (el, which, before, content = null, shows = false) => {
    const s = getComputedStyle(el, which);
    const c = content === null ? s.content : content;
    if (!c || c === 'none' || (content === null && c === 'normal')
        || s.display === 'none' || s.visibility !== 'visible') return '';
    if (filterUnknown(s.filter)) throw new Unreadable('url() filter on generated text');
    if (parseFloat(s.opacity) <= 0 || filterZero(s.filter)) return '';
    const raw = contentText(el, c);
    if (shows && !raw.trim() && !paintsBox(s)) return '';
    const text = transformed(collapsed(raw, s), s.textTransform, before, langOf(el));
    // A space set out of flow may join or split words: any text counts. A
    // list marker's text is checked as ::before/::after text is.
    if (text && !plainGenerated(el, s)) {
      throw new Unreadable('generated text set where no Range measures it');
    }
    return text;
  };
  // Whether an element with no box shows text through its ::before,
  // ::after or ::marker (which): plain spaces there paint nothing; text
  // that cannot be read counts as shown, for the reader to halt on.
  const generatedShows = (el, which) => {
    try {
      const text = which === '::marker'
        ? markerText(el, getComputedStyle(el), '', true)
        : pseudoText(el, which, '', null, true);
      return text.trim() !== '';
    } catch (e) {
      if (e instanceof Unreadable) return true;
      throw e;
    }
  };
  // The text of a list item's marker (style s): its ::marker content, else,
  // with no image drawn in its place, its list-style-type when that is a
  // string ("10 ") or a bullet (none); either read as pseudoText() reads
  // ::before text, and a hidden item's marker shows none. A counter style
  // ("10." for <ol start="10">) numbers it: Unreadable, never left out. Only a
  // gradient is sure to draw in its place: a url() image that fails to
  // load leaves the counter shown, and whether it loaded cannot be told.
  // A string with a url() image set is Unreadable too: one that loads
  // hides it, one that fails shows it ("10 mg"), and which cannot be told.
  const BULLETS = new Set(['none', 'disc', 'circle', 'square', 'disclosure-open',
    'disclosure-closed']);
  const GRADIENT = /^(repeating-)?(linear|radial|conic)-gradient\(/;
  const markerText = (el, s, before, shows = false) => {
    const ms = getComputedStyle(el, '::marker');
    // Hidden, faded or not displayed, it paints nothing, whatever it holds.
    if (ms.display === 'none' || ms.visibility !== 'visible') return '';
    if (filterUnknown(ms.filter)) throw new Unreadable('url() filter on a marker');
    if (parseFloat(ms.opacity) <= 0 || filterZero(ms.filter)) return '';
    if (ms.content !== 'normal') {
      return pseudoText(el, '::marker', before, null, shows);
    }
    if (GRADIENT.test(s.listStyleImage) || BULLETS.has(s.listStyleType)) return '';
    // A string drawn only when no image is: with a url() image, which may
    // or may not have loaded in its place, neither read nor left out.
    if (/^["']/.test(s.listStyleType) && s.listStyleImage === 'none') {
      return pseudoText(el, '::marker', before, s.listStyleType, shows);
    }
    throw new Unreadable('list marker the screen may or may not show');
  };
  const NO_VALUE = new Set(['password', 'hidden', 'checkbox', 'radio', 'file',
    'image', 'range', 'color']);
  const fieldText = el => {
    const tag = el.localName;
    if (tag === 'select') return [...el.selectedOptions].map(o => o.label || o.text).join(' ');
    if (tag === 'textarea') return el.value;
    if (tag === 'input') return NO_VALUE.has(el.type) ? '' : el.value;
    return null;
  };
  // An atomic inline box (inline-block, inline-flex, a replaced element):
  // its text starts a new word, as does the text after one that shows no
  // text; after one that does, the text goes on from its last character.
  const REPLACED = new Set(['img', 'video', 'canvas', 'svg', 'iframe', 'embed',
    'object']);
  const atomic = (el, s) => /^inline-/.test(s.display)
    || (s.display === 'inline' && REPLACED.has(el.localName));
  const BREAK = {};
  const renderedText = (root, skip) => {
    const out = [];
    // The last character rendered so far, '' for none: an inline box
    // ("micro<span>gram</span>") goes on with the word it ends, a block's
    // edge (a space) or an atomic inline's (BREAK, an object replacement
    // character) does not.
    const before = () => {
      for (let k = out.length - 1; k >= 0; k--) {
        if (out[k] === BREAK) return '\ufffc';
        if (out[k]) return [...out[k].slice(-2)].pop();
      }
      return '';
    };
    // In the order shown: a shadow host renders its shadow root, never its
    // own children, which show only where a slot takes them (a slot with
    // none assigned shows its own children).
    const kids = node => {
      for (const c of flatKids(node)) {
        if (c.nodeType === 3) {
          const text = shownText(c);
          if (text) {
            const el = flatParent(c);
            out.push(transformed(text, getComputedStyle(el).textTransform,
              before(), langOf(el)));
          }
        } else if (c.nodeType === 1) {
          visit(c);
        }
      }
    };
    const visit = el => {
      if (skip && skip.has(el)) return;
      const s = getComputedStyle(el);
      if (s.display === 'none') return;
      const on = shown(el);
      const block = !s.display.startsWith('inline') && s.display !== 'contents';
      if (block) out.push(' ');
      const breaks = atomic(el, s), from = out.length;
      if (breaks) out.push(BREAK);
      if (on && s.display.includes('list-item')) out.push(markerText(el, s, before()));
      if (on) out.push(pseudoText(el, '::before', before()));
      const value = fieldText(el);
      if (value !== null) {
        if (on) out.push(' ', value, ' ');
      } else if (el.localName === 'br') {
        out.push(' ');
      } else {
        kids(el);
      }
      if (on) out.push(pseudoText(el, '::after', before()));
      if (breaks && !out.slice(from + 1).some(x => x && x !== BREAK)) out.push(BREAK);
      if (block) out.push(' ');
    };
    visit(root);
    return out.filter(x => x !== BREAK).join('');
  };
  // Every element in the order Playwright matches CSS: a root's own
  // elements first, then each open shadow root in it, in tree order.
  const everything = (root, out) => {
    const all = root.querySelectorAll('*');
    for (const e of all) out.push(e);
    for (const e of all) if (e.shadowRoot) everything(e.shadowRoot, out);
    return out;
  };
  // Index just past the CSS escape at text[i] (a backslash): up to six hex
  // digits and the one space that ends them, or else the next character.
  const escapeEnd = (text, i) => {
    const m = /^[0-9a-fA-F]{1,6}[ \t\r\n\f]?/.exec(text.slice(i + 1, i + 8));
    return m ? i + 1 + m[0].length : i + 2;
  };
  const probe = document.createDocumentFragment();
  // The pseudo-class named at text[i] (a colon), its CSS escapes decoded
  // (":\73 cope" is ":scope"), lowercased, and the index just past it.
  const pseudoAt = (text, i) => {
    let name = '', j = i + 1;
    while (j < text.length) {
      if (text[j] === '\\') {
        const end = escapeEnd(text, j);
        name += unescapeCss(text.slice(j, end));
        j = end;
      } else if (/[-\w]/.test(text[j]) || text.charCodeAt(j) > 0x7f) {
        name += text[j++];
      } else {
        break;
      }
    }
    return [name.toLowerCase(), j];
  };
  const PSEUDO = new Set(['is', 'where', 'matches', '-webkit-any', 'not', 'has']);
  // A compound selector as [selector the browser matches, :is()/:where()
  // selector lists each matched here, through shadow roots].
  // A colon starts a pseudo-class unless it follows another (a pseudo-
  // element): an escaped colon (".with\:") is a character, never that.
  const compound = text => {
    let native = '', subs = [], quote = null, depth = 0, colon = -2;
    for (let i = 0; i < text.length; i++) {
      const ch = text[i];
      if (ch === '\\') {
        const end = escapeEnd(text, i);
        native += text.slice(i, end);
        i = end - 1;
        continue;
      }
      if (quote) { native += ch; if (ch === quote) quote = null; continue; }
      if (ch === '"' || ch === "'") { quote = ch; native += ch; continue; }
      if (ch === '[') depth++;
      if (ch === ']') depth--;
      // A pseudo-element is no selector to Playwright, at the top or in
      // an :is(), :where() or :not() list (each read here as compounds):
      // ":is(#item, ::before)" is refused, never read as #item.
      if (depth === 0 && ch === ':' && colon === i - 1) {
        throw new SyntaxError('openadapt: a pseudo-element is no selector');
      }
      const [pseudo, after] = depth === 0 && ch === ':' && colon !== i - 1
        ? pseudoAt(text, i) : ['', i];
      if (ch === ':') colon = i;
      if (!PSEUDO.has(pseudo) || text[after] !== '(') { native += ch; continue; }
      let j = after + 1, level = 1, q = null;
      for (; j < text.length && level; j++) {
        const c = text[j];
        if (c === '\\') { j = escapeEnd(text, j) - 1; continue; }
        if (q) { if (c === q) q = null; continue; }
        if (c === '"' || c === "'") q = c;
        else if (c === '(') level++;
        else if (c === ')') level--;
      }
      if (level) throw new SyntaxError(text);
      const name = pseudo;
      const groups = parse(text.slice(after + 1, j - 1), true);
      if (name === 'has') throw new SyntaxError('openadapt: :has() is not matched here');
      if (name === 'not') {
        if (groups.some(g => g.length > 1 || g[0][2].length)) {
          throw new SyntaxError('openadapt: a :not() with a combinator is not matched here');
        }
        native += text.slice(i, j);
      } else {
        subs.push(groups);
      }
      i = j - 1;
    }
    return [native || '*', subs];
  };
  const CSS_SPACE = /^[ \t\r\n\f]$/;
  // Whether text holds a CSS comment (outside its strings and escapes).
  const commented = text => {
    for (let i = 0, quote = null; i < text.length; i++) {
      if (text[i] === '\\') i = escapeEnd(text, i) - 1;
      else if (quote) { if (text[i] === quote) quote = null; }
      else if (text[i] === '"' || text[i] === "'") quote = text[i];
      else if (text[i] === '/' && text[i + 1] === '*') return true;
    }
    return false;
  };
  const parsed = new Map();
  // Selector groups, each a list of [combinator before, selector the
  // browser matches, :is()/:where() lists]. The whole selector trimmed
  // first as Playwright trims a part (JavaScript's trim: a no-break space
  // too, ".g\u00a0" is ".g"), its CSS then read by CSS whitespace alone.
  // One with a comment, a token boundary that is no whitespace, is left
  // to Playwright's own engine (pqAll), which reads it as Playwright does.
  const parse = (raw, inner) => {
    const key = (inner ? 'i:' : 'o:') + raw;
    if (parsed.has(key)) return parsed.get(key);
    const trimmed = inner ? raw : raw.trim();
    const sel = !inner && trimmed.startsWith('css=') ? trimmed.slice(4) : trimmed;
    if (commented(sel)) throw new SyntaxError('openadapt: a comment is read by pqAll');
    probe.querySelector(sel);  // throws unless the whole selector is CSS
    const groups = [];
    let parts = [], cur = '', pending = null, depth = 0, quote = null, colon = -2;
    const flush = () => {
      if (cur) { parts.push([pending, ...compound(cur)]); cur = ''; pending = null; }
    };
    for (let i = 0; i < sel.length; i++) {
      const ch = sel[i];
      if (ch === '\\') {
        const end = escapeEnd(sel, i);
        cur += sel.slice(i, end);
        i = end - 1;
        continue;
      }
      if (quote) { cur += ch; if (ch === quote) quote = null; continue; }
      if (ch === '"' || ch === "'") { quote = ch; cur += ch; continue; }
      // :scope is the element a match starts from, which differs here from
      // Playwright's own match: refused, never read as another element.
      if (ch === ':' && colon !== i - 1) {
        const [pseudo, after] = pseudoAt(sel, i);
        if (pseudo === 'scope' && sel[after] !== '(') {
          throw new SyntaxError('openadapt: :scope is not matched here');
        }
      }
      if (ch === ':') colon = i;
      if (ch === '(' || ch === '[') depth++;
      if (ch === ')' || ch === ']') depth--;
      // CSS whitespace alone (space, tab, CR, LF, FF): a no-break space
      // is a name character (".g\u00a0row" is one class), never a combinator.
      if (depth === 0 && CSS_SPACE.test(ch)) { if (cur) { flush(); pending = ' '; } continue; }
      if (depth === 0 && '>+~'.includes(ch)) {
        flush();
        if (!parts.length) throw new SyntaxError(raw);
        pending = ch;
        continue;
      }
      if (depth === 0 && ch === ',') {
        flush();
        if (!parts.length) throw new SyntaxError(raw);
        groups.push(parts);
        parts = [];
        pending = null;
        continue;
      }
      cur += ch;
    }
    flush();
    if (!parts.length || (pending && pending !== ' ')) throw new SyntaxError(raw);
    groups.push(parts);
    parsed.set(key, groups);
    return groups;
  };
  const one = (el, part) => el.matches(part[1])
    && part[2].every(groups => groups.some(g => fits(el, g, g.length - 1)));
  // Right to left, each ancestor step crossing a shadow root to its host.
  const fits = (el, parts, i) => {
    if (!one(el, parts[i])) return false;
    if (i === 0) return true;
    const c = parts[i][0];
    if (c === '>') { const p = parentOf(el); return !!p && fits(p, parts, i - 1); }
    if (c === '+') {
      const p = el.previousElementSibling;
      return !!p && fits(p, parts, i - 1);
    }
    const step = c === '~' ? e => e.previousElementSibling : parentOf;
    for (let p = step(el); p; p = step(p)) if (fits(p, parts, i - 1)) return true;
    return false;
  };
  let pool = null;
  const matching = raw => {
    let groups;
    try {
      groups = parse(raw, false);
    } catch (e) {
      if (e instanceof Unreadable) throw e;
      return pqAll(raw);
    }
    pool = pool || everything(document, []);
    return pool.filter(el => groups.some(parts => fits(el, parts, parts.length - 1)));
  };
  // Whether parsed groups hold a selector list: at the top (".a, .b") or in
  // an :is()/:where() (":is(.a, .b)").
  const branches = groups => groups.length > 1
    || groups.some(parts => parts.some(p => p[2].some(branches)));
  // Whether raw is CSS matched here holding a selector list, whose order
  // across shadow roots may not be Playwright's; one Playwright's own
  // engine matched (pqAll) is in its order.
  const listed = raw => {
    let groups;
    try {
      groups = parse(raw, false);
    } catch (e) {
      if (e instanceof Unreadable) throw e;
      return false;
    }
    return branches(groups);
  };
  // The shown matches of raw, in order. Playwright orders a selector list's
  // matches across shadow roots otherwise than a single selector's (each
  // shadow root's in place, not after the light DOM), so a list whose shown
  // matches lie in two trees and read differently is refused: the first
  // here might not be the one Playwright reads.
  // With any, only whether some match shows, true at the first that does:
  // no text of any read, a counter's ::before or a row in another tree.
  const shownMatching = (raw, any = false) => {
    if (any) return matching(raw).some(shown);
    const els = matching(raw).filter(shown);
    if (els.length > 1 && listed(raw)
        && new Set(els.map(e => e.getRootNode())).size > 1
        && new Set(els.map(e => renderedText(e).split(/\s+/).join(' ').trim())).size > 1) {
      throw new SyntaxError('openadapt: a selector list reads differently across trees');
    }
    return els;
  };
"""
    + _PW_QUERY_JS
)

#: Where :data:`_WATCH_JS` keeps its watch of the page, on the document.
_WATCH_KEY = "openadapt:watch"

#: Watch the page (the document and each open shadow root in it) for any
#: change to its nodes, attributes or text, and for any input a person
#: makes (a box checked, a value typed: ``input`` and ``change``, which no
#: node records), until the read after the query takes it
#: (:data:`_TAKE_WATCH_JS`): what changed
#: between a Playwright query and that read, even changed back, makes the
#: query's elements no account of the page. A form control's state set by
#: script (``.checked``, ``.value``, ``.selected``, ``.selectedIndex``,
#: ``.indeterminate``, ``.disabled``, a form's ``reset()``, a validity set
#: by ``setCustomValidity()`` or ``ElementInternals.setValidity()``) fires
#: neither: each such setter or method is watched while the watch lasts,
#: any call a change even when undone at once, as are the focus moving
#: and the URL's fragment (``:focus``, ``:target``), and every control's
#: state, its validity and the state pseudo-classes it matches
#: (``:valid``, ``:in-range``, ``:required``, ...) too, is compared with
#: what it was when the watch began (``state()``), so a checkbox checked
#: by script between two queries, and checked back, is a change all the
#: same.
_WATCH_JS = (
    "() => {"
    f"const key = Symbol.for({json.dumps(_WATCH_KEY)});"
    """
  if (document[key]) document[key].stop();
  const w = {seen: false, undo: []};
  w.obs = new MutationObserver(() => { w.seen = true; });
  const input = () => { w.seen = true; };
  const roots = [document];
  for (let i = 0; i < roots.length; i++) {
    for (const e of roots[i].querySelectorAll('*')) if (e.shadowRoot) roots.push(e.shadowRoot);
  }
  const STATES = [':valid', ':invalid', ':in-range', ':out-of-range', ':required',
    ':read-only'];
  const states = e => STATES.map(p => { try { return e.matches(p); } catch (x) { return null; } });
  w.state = () => {
    const out = [];
    for (const r of roots) {
      for (const e of r.querySelectorAll(
        'input, select, textarea, option, button, fieldset, object, output')) {
        const v = e.validity;
        out.push([e.checked, e.indeterminate, e.selected, e.disabled,
          typeof e.value === 'string' ? e.value : null,
          v ? v.valid : null, typeof e.validationMessage === 'string'
            ? e.validationMessage : null, e.willValidate, ...states(e)]);
      }
    }
    let a = document.activeElement;
    while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
    out.push([a ? a.localName : null, location.href]);
    return JSON.stringify(out);
  };
  w.began = w.state();
  // A setter or method of a form control, watched while the watch lasts
  // and put back as it was when it ends.
  const hook = (proto, name) => {
    const d = proto && Object.getOwnPropertyDescriptor(proto, name);
    if (!d || !d.configurable) return;
    const own = d.set ? {...d, set(v) { w.seen = true; return d.set.call(this, v); }}
      : typeof d.value === 'function'
        ? {...d, value(...a) { w.seen = true; return d.value.apply(this, a); }} : null;
    if (!own) return;
    Object.defineProperty(proto, name, own);
    w.undo.push(() => Object.defineProperty(proto, name, d));
  };
  const watched = {
    HTMLInputElement: ['checked', 'value', 'indeterminate', 'disabled', 'valueAsNumber',
      'valueAsDate', 'stepUp', 'stepDown', 'setRangeText', 'setCustomValidity'],
    HTMLSelectElement: ['value', 'selectedIndex', 'disabled', 'setCustomValidity'],
    HTMLOptionElement: ['selected', 'disabled'],
    HTMLTextAreaElement: ['value', 'disabled', 'setRangeText', 'setCustomValidity'],
    HTMLButtonElement: ['disabled', 'value', 'setCustomValidity'],
    HTMLFieldSetElement: ['disabled', 'setCustomValidity'],
    HTMLObjectElement: ['setCustomValidity'],
    HTMLOutputElement: ['value', 'setCustomValidity'],
    HTMLFormElement: ['reset'],
    ElementInternals: ['setValidity', 'setFormValue'],
  };
  for (const [cls, names] of Object.entries(watched)) {
    for (const n of names) hook(window[cls] && window[cls].prototype, n);
  }
  // A change event stays in its shadow root: each root is listened on.
  const EVENTS = ['input', 'change', 'reset', 'focusin', 'focusout'];
  const each = how => {
    roots.forEach(r => EVENTS.forEach(t => r[how](t, input, true)));
    ['hashchange', 'popstate'].forEach(t => window[how](t, input, true));
  };
  w.stop = () => {
    w.obs.disconnect();
    each('removeEventListener');
    w.undo.splice(0).reverse().forEach(f => f());
  };
  each('addEventListener');
  for (const r of roots) {
    w.obs.observe(r, {subtree: true, childList: true, attributes: true,
      characterData: true});
  }
  document[key] = w;
}"""
)

#: Whether the page changed since :data:`_WATCH_JS` began watching it,
#: the watch ended either way (``takeWatch()``): none watching is a change.
_TAKE_WATCH_JS = (
    f"const watchKey = Symbol.for({json.dumps(_WATCH_KEY)});"
    """
  const takeWatch = () => {
    const watch = document[watchKey];
    const moved = !watch || watch.seen || watch.obs.takeRecords().length > 0
      || watch.state() !== watch.began;
    if (watch) {
      watch.stop();
      delete document[watchKey];
    }
    return moved;
  };
"""
)

#: End :data:`_WATCH_JS`'s watch, if one is left, its setters put back: a
#: look that halted, or never read, before taking it.
_UNWATCH_JS = (
    "() => {"
    f"const key = Symbol.for({json.dumps(_WATCH_KEY)});"
    "if (document[key]) { document[key].stop(); delete document[key]; } }"
)

#: What :data:`_SHOWN_JS` returns for a selector only Playwright can parse.
_NOT_CSS = "openadapt:not-css"

#: What a look returns for text shown that :data:`_LOOK_JS` cannot read (a
#: CSS counter's value).
_UNREADABLE = "openadapt:unreadable"

#: Where :data:`_FORMDATA_HEARS_JS` leaves its check of whether page code
#: hears a form's payload built (``formdata``), set up through DevTools
#: before a look at a list's forms
#: (:meth:`PlaywrightAnchorKernel._mark_formdata_heard`).
_FORMDATA_HEARD_KEY = "openadapt.formdataHeard"

#: Run through DevTools on ``[getEventListeners, seen]`` (the console's
#: own, and every element on the page a moment before), given every closed
#: shadow root on the page: leaves on the document (:data:`_FORMDATA_HEARD_KEY`)
#: a check, run in the task of a look, of whether page code hears form
#: ``f``'s ``formdata`` event: a listener (or ``onformdata``) on the
#: window or on any node the event passes on its way up, as the DOM builds
#: its path (a node's slot, in a closed shadow root too, found among that
#: root's slots; a shadow root's host; else its parent), read past any
#: control named after a property ("parentNode"); or an element on that
#: path not seen before (put in since, with a closed root DevTools never
#: found). The check returns a boolean alone: no closed root, slot or
#: listener is handed to the page's scripts.
_FORMDATA_HEARS_JS = (
    "function(...roots) {"
    + _UP_JS
    + """
  const [gel, seen] = this;
  const all = DocumentFragment.prototype.querySelectorAll;
  const assigned = HTMLSlotElement.prototype.assignedNodes;
  const closedOf = new Map();
  for (const r of roots) {
    const host = domHost(r);
    if (host) closedOf.set(host, r);
    for (const e of all.call(r, '*')) seen.add(e);
  }
  const up = n => {
    const slot = domSlot(n);
    if (slot) return slot;
    if (domNodeType(n) === 11) return domHost(n);
    const p = domParentNode(n), r = p && closedOf.get(p);
    if (r) {
      for (const s of all.call(r, 'slot')) {
        if (assigned.call(s).includes(n)) return s;
      }
    }
    return p;
  };
  const listens = n => {
    const said = gel(n);
    return !!(said && said.formdata && said.formdata.length);
  };
  document[Symbol.for("""
    + json.dumps(_FORMDATA_HEARD_KEY)
    + """)] = f => {
    if (listens(window)) return true;
    const met = new Set();
    for (let n = f; n; n = up(n)) {
      if (met.has(n) || (domNodeType(n) === 1 && !seen.has(n)) || listens(n)) return true;
      met.add(n);
    }
    return false;
  };
}"""
)

#: What :data:`_ROWS_JS` returns to be asked again once the check of the
#: page's ``formdata`` listeners is set up, and what it reads a payload
#: page code makes as.
_ASK_HEARD = "openadapt:ask-formdata"
_OPAQUE = "openadapt:opaque"

#: What :data:`_ROWS_JS` reads a form-associated element's form's payload
#: as, followed by its place among the forms it left for
#: :data:`_FORM_PAYLOADS_JS` (on the document, :data:`_PAYLOAD_FORMS_KEY`)
#: to build apart from it.
_PAYLOAD_LATER = "openadapt:payload:"
_PAYLOAD_FORMS_KEY = "openadapt.payloadForms"

#: The shown elements of one anchor, each as ``[rendered text, enabled]``,
#: or with ``pick`` the first shown one itself (null for none), or with
#: ``pick`` ``'any'`` only whether one shows, no text read. The selector is matched in the same task (:data:`_LOOK_JS`); one
#: :data:`_LOOK_JS` cannot match, or cannot be sure to order as Playwright
#: does, takes the elements Playwright found for it, in its order (``null``
#: when it has none: then :data:`_NOT_CSS` comes back and the caller passes
#: them), only while nothing on the page changed since :data:`_WATCH_JS`
#: began watching, before that query (:data:`_MOVED` else). Text it cannot
#: read returns :data:`_UNREADABLE`.
_SHOWN_JS = (
    "([sel, found, pick]) => {"
    + _LOOK_JS
    + _TAKE_WATCH_JS
    + """
  try {
    let els;
    const any = pick === 'any';
    if (found === null) {
      try {
        els = shownMatching(sel, any);
      } catch (e) {
        if (e instanceof Unreadable) throw e;
        return 'openadapt:not-css';
      }
    } else if (takeWatch()) {
      return 'openadapt:moved';
    } else {
      els = any ? found.some(shown) : found.filter(shown);
    }
    if (any) return els;
    if (pick) return els[0] || null;
    return els.map(el => [renderedText(el), enabled(el)]);
  } catch (e) {
    if (e instanceof Unreadable) return 'openadapt:unreadable';
    throw e;
  }
}
"""
)


def _unquote(raw: str) -> tuple[str, str] | None:
    """A quoted string and what follows it (``"No rows"i`` is ``No rows``,
    ``i``), escapes undone (:func:`_unescape`); None when ``raw`` is not
    one."""
    raw = raw.strip(_CSS_SPACE)
    if len(raw) < 2 or raw[0] not in "\"'":
        return None
    q, i = raw[0], 1
    while i < len(raw):
        c = raw[i]
        if c == "\\" and i + 1 < len(raw):
            i += 2
            continue
        if c == q:
            return _unescape(raw[1:i], q), raw[i + 1 :].strip(_CSS_SPACE)
        i += 1
    return None


def _unescape(body: str, quote: str) -> str:
    """A quoted string's ``body`` with its escapes undone, read as JSON
    (``"Caf\\u00e9"`` is "Café"), a single-quoted one's ``\\'`` too; where
    JSON reads none, a backslash keeps the character after it."""
    if quote == "'":
        # As the same string double-quoted: \' is ', " needs its escape.
        out, i = [], 0
        while i < len(body):
            c = body[i]
            if c == "\\" and i + 1 < len(body):
                out.append("'" if body[i + 1] == "'" else body[i : i + 2])
                i += 2
                continue
            out.append('\\"' if c == '"' else c)
            i += 1
        body = "".join(out)
    try:
        return str(json.loads(f'"{body}"', strict=False))
    except ValueError:
        return re.sub(r"\\(.)", r"\1", body, flags=re.S)


#: JavaScript's whitespace (``\\s``, what ``trim()`` strips), which
#: Playwright's text engine collapses: U+FEFF and the no-break spaces too,
#: never U+001C to U+001F or U+0085, which Python's ``str.split`` takes.
_JS_SPACE = "[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"


def _pw_spaces(text: str) -> str:
    """``text`` with its whitespace collapsed as Playwright's text engine
    collapses it (:data:`_JS_SPACE`), zero-width spaces dropped, and soft
    hyphens where the Playwright installed drops them
    (:data:`_PW_DROPS_SOFT_HYPHEN`)."""
    bare = re.sub("[\u200b\u00ad]" if _PW_DROPS_SOFT_HYPHEN else "\u200b", "", text)
    return re.sub(f"{_JS_SPACE}+", " ", bare).strip(" ")


def _text_query(body: str, internal: bool) -> list[str] | None:
    """What a ``text=`` (``internal``: ``internal:text=``) query's ``body``
    asks, as ``[how, text, flags]``, read as Playwright's text engine reads
    it: a ``/.../`` regex; a body wrapped whole in one kind of quote (or,
    internal, ``"..."i`` or ``"..."s``) unquoted whole, a public one by
    dropping each backslash and keeping the character after it (``"Say
    "go""`` is ``Say "go"``, ``"Caf\\u00e9"`` is "Cafu00e9"), an internal
    one as JSON ("Café", and ``'...'`` none); ``runs`` (public quoted: some run of text right
    in the element), ``exact`` (internal quoted, or ``s``: all of it),
    ``contains`` (any case) for the rest, the body as given. None for an
    internal body JSON cannot read (``"Another\\q row"s``), which
    Playwright refuses: it is never matched here."""
    if body[:1] == "/" and body.rfind("/") > 0:
        cut = body.rfind("/")
        return ["regex", body[1:cut], body[cut + 1 :]]
    wrapped = len(body) > 1 and body[0] == body[-1] and body[0] in "\"'"
    # As Playwright reads it: "..."i or "..."s from two characters on, so
    # "i is an unterminated JSON string, refused.
    suffixed = (
        internal and len(body) > 1 and body[0] == body[-2] == '"' and body[-1] in "is"
    )
    if not wrapped and not suffixed:
        return ["contains", _pw_spaces(body), ""]
    quoted = body if wrapped else body[:-1]
    if internal:
        try:
            text = json.loads(quoted)
        except ValueError:
            return None
        if not isinstance(text, str):
            return None
    else:
        text = re.sub(r"\\(.)", r"\1", quoted[1:-1], flags=re.S)
    how = (
        "contains"
        if not wrapped and body[-1] == "i"
        else "exact"
        if internal
        else "runs"
    )
    return [how, _pw_spaces(text), ""]


#: CSS whitespace (CSS Syntax Level 3: space, tab, CR, LF, FF), all the
#: CSS tokenizer skips: a no-break space or any other JavaScript ``\\s``
#: is a name character in CSS (``.g\u00a0row`` is one class).
_CSS_SPACE = " \t\r\n\f"

#: The characters JavaScript's ``trim()`` strips (:data:`_JS_SPACE`), which
#: Playwright trims a selector's parts by: U+FEFF too, never U+001C to
#: U+001F or U+0085, which Python's ``str.strip`` takes.
_JS_TRIM = (
    "\t\n\v\f\r \u00a0\u1680"
    + "".join(map(chr, range(0x2000, 0x200B)))
    + "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


#: The functions Playwright's CSS parser reads itself, a selector inside
#: each (``customCSSNames``): a comment in one is read as at the top.
_PW_CSS_NAMES = frozenset(
    {
        "not",
        "is",
        "where",
        "has",
        "scope",
        "light",
        "visible",
        "text",
        "text-matches",
        "text-is",
        "has-text",
        "above",
        "below",
        "right-of",
        "left-of",
        "near",
        "nth-match",
    }
)


def _css_uncommented(css: str) -> str | None:
    """``css`` with its comments taken out (outside its strings), as
    Playwright's parser reads them: a comment is no token, and the tokens
    on either side of it are joined (``./**/flag``, ``.fl/**/ag`` and
    ``.flag/**/.end`` are ``.flag`` and ``.flag.end``; ``.flag /**/ .end``
    keeps its spaces). A hex escape just before one is ended there
    (``\\66/**/lag`` is ``f`` then ``lag``). None for one left open, or,
    where Playwright's parser reads a selector (not inside ``[...]`` or the
    arguments of a function the browser reads, such as ``:nth-child()``,
    whose tokens it copies joined: ``[data-code=id/**/12]`` is
    ``[data-code=id12]``; a function named with escapes, ``:\\69s(``, is
    ``:is(``), one it cannot read across: a name or escape before it and a
    digit or a function after it (``.fl/**/1``, ``:has-te/**/xt(...)``), a
    lone ``#`` before it (``#/**/flag``: no name follows the ``#``) or a
    number after it (``.f/**/-1``, ``.flag/**/.5``)."""
    hex_escape = re.compile(r"\\[0-9a-fA-F]{1,6}")
    number = re.compile(r"[+-]?\.?[0-9]")
    # A name read whole up to a "(", each escape with the one space that
    # ends it ("\78 t(" is "xt(").
    function = re.compile(
        r"(?:[-\w\u0080-\U0010ffff]|\\(?:[0-9a-fA-F]{1,6}[ \t\r\n\f]?|.))*\(", re.S
    )
    out: list[str] = []
    quote: str | None = None
    last = ""
    # Whether each open bracket reads a selector: "(" of one of
    # Playwright's own functions (:is, :has, :not, ...) does; "[" and any
    # other "(" are copied token by token.
    reads: list[bool] = []
    i = 0
    while i < len(css):
        c = css[i]
        if c == "\\":
            # An escape whole: a hex one with the one space that ends it.
            m = re.match(r"\\(?:[0-9a-fA-F]{1,6}[ \t\r\n\f]?|.?)", css[i:], re.S)
            last = m.group(0) if m else c
            out.append(last)
            i += len(last)
            continue
        if quote:
            quote = None if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c == "[":
            reads.append(False)
        elif c == "(":
            # The function named just before, its escapes decoded (":\69s("
            # is ":is("), as Playwright's parser names it.
            tail = "".join(out[-200:])
            at = tail.rfind(":")
            name, after = _pseudo_at(tail, at) if at >= 0 else ("", -1)
            reads.append(after == len(tail) and name in _PW_CSS_NAMES)
        elif c in ")]" and reads:
            reads.pop()
        elif css.startswith("/*", i):
            end = css.find("*/", i + 2)
            if end == -1:
                return None
            i = end + 2
            # Inside [...] or a function the browser reads, tokens are
            # copied as they come, joined across it.
            named = last.startswith("\\") or bool(
                re.fullmatch(r"[-\w\u0080-\U0010ffff]", last)
            )
            if all(reads) and (
                (named and (re.match(r"[0-9]", css[i:]) or function.match(css, i)))
                or last == "#"
                or number.match(css, i)
            ):
                return None
            if hex_escape.fullmatch(last) and out[-1] != " ":
                out.append(" ")
            continue
        out.append(c)
        last = c
        i += 1
    return "".join(out)


def _selector_parts(selector: str) -> list[tuple[str, str, int, bool]]:
    """A Playwright selector's ``>>`` parts as Playwright 1.61's
    ``parseSelectorString`` splits them, each ``(name, body, start,
    capture)``,
    ``start`` where the part's own text begins in ``selector`` (just past
    its ``>>``): never split on a ``>>`` inside quotes (``main >>
    text="A >> B"`` is two parts), but a quote after a ``text=`` body has
    begun (``text= "A >> B"``) opens nothing; each part trimmed as
    JavaScript trims, its engine name before the first ``=`` (letters,
    digits, ``_-+:*``) and its body after it verbatim (``text= "Invoice
    row"`` has the body `` "Invoice row"``), a part wrapped whole in quotes
    a ``text`` body, ``//`` or ``..`` XPath, the rest CSS; a name's leading
    ``*`` is Playwright's capture, taken off it (``*text`` is ``text``,
    ``capture`` true)."""
    parts: list[tuple[str, str, int, bool]] = []

    def append(start: int, end: int) -> None:
        part = selector[start:end].strip(_JS_TRIM)
        eq = part.find("=")
        if eq != -1 and re.fullmatch(r"[a-zA-Z_0-9+:*-]+", part[:eq].strip(_JS_TRIM)):
            name, body = part[:eq].strip(_JS_TRIM), part[eq + 1 :]
        elif len(part) > 1 and part[0] in "\"'" and part[-1] == part[0]:
            name, body = "text", part
        elif re.match(r"\(*//", part) or part.startswith(".."):
            name, body = "xpath", part
        else:
            name, body = "css", part
        capture = name.startswith("*")
        parts.append((name[1:] if capture else name, body, start, capture))

    if ">>" not in selector:
        append(0, len(selector))
        return parts
    text_prefix = re.compile(f"{_JS_SPACE}*text{_JS_SPACE}*=([^\n\r\u2028\u2029]*)")
    index = start = 0
    quote: str | None = None
    while index < len(selector):
        c = selector[index]
        if c == "\\" and index + 1 < len(selector):
            index += 2
        elif c == quote:
            quote = None
            index += 1
        elif quote is None and c in "\"'`":
            m = text_prefix.fullmatch(selector[start:index])
            if not (m and m.group(1)):
                quote = c
            index += 1
        elif quote is None and selector.startswith(">>", index):
            append(start, index)
            index += 2
            start = index
        else:
            index += 1
    append(start, len(selector))
    return parts


def _pseudo_at(css: str, i: int) -> tuple[str, int]:
    """The pseudo-class named at ``css[i]`` (a colon), as CSS and
    Playwright read it: its escapes decoded (``:text\\-is`` and
    ``:t\\65xt-is`` are ``:text-is``) and lowercased (``:TEXT-IS`` is
    too), and the index just past its name."""
    name: list[str] = []
    j = i + 1
    while j < len(css):
        c = css[j]
        if c == "\\" and j + 1 < len(css):
            hexed = re.match(r"[0-9a-fA-F]{1,6}[ \t\r\n\f]?", css[j + 1 : j + 8])
            if hexed:
                code = int(hexed.group(0).strip(), 16)
                name.append(chr(code) if 0 < code <= 0x10FFFF else "\ufffd")
                j += 1 + len(hexed.group(0))
            else:
                name.append(css[j + 1])
                j += 2
        elif c.isalnum() or c in "-_" or ord(c) > 0x7F:
            name.append(c)
            j += 1
        else:
            break
    return "".join(name).lower(), j


def _pseudo_ask(pseudo: str, arg: str) -> list[str] | None:
    """What one text pseudo-class asks, as ``[how, text, flags]``."""
    arg = arg.strip(_CSS_SPACE)
    if pseudo == "text-matches":
        quoted = _unquote(arg)
        if quoted is None:
            return None
        flags = _unquote(quoted[1].lstrip(",")) if quoted[1] else None
        return ["regex", quoted[0], flags[0] if flags else ""]
    rx = re.fullmatch(r"/(.*)/([a-z]*)", arg, re.S)
    if rx:
        return ["regex", rx.group(1), rx.group(2)]
    quoted = _unquote(arg)
    text = _pw_spaces(quoted[0] if quoted else arg)
    # Playwright's :text-is, like a quoted text=, holds for a run of text
    # right in the element: "No rows" in <main>No rows<i>Help</i></main>.
    return ["runs" if pseudo == "text-is" else "contains", text, ""]


def _css_text_branches(css: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """Each comma-separated branch of ``css``, as ``(branch, found)``:
    ``found`` every one of Playwright's text pseudo-classes (``:has-text``,
    ``:text``, ``:text-is``, ``:text-matches``) in the branch's last
    compound selector, each ``(name, argument)``, outside quotes and any
    other function (``:not(:has-text("x"))`` asks nothing of the element)
    and past every combinator (``main:has-text("x") p`` asks it of
    ``main``, not the ``p`` matched); ``branch`` the branch with all of
    its text pseudo-classes taken out (``main:has-text("x") p`` is ``main
    p``)."""
    names = ("has-text", "text-is", "text-matches", "text")
    out: list[tuple[str, list[tuple[str, str]]]] = []
    bare: list[str] = []
    found: list[tuple[str, str]] = []
    depth, i, quote = 0, 0, ""

    def close() -> None:
        out.append(("".join(bare).strip(_CSS_SPACE), list(found)))
        bare.clear()
        found.clear()

    while i < len(css):
        c = css[i]
        if quote:
            if c == "\\":
                bare.append(css[i : i + 2])
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c == "\\":
            bare.append(css[i : i + 2])
            i += 2
            continue
        elif c in "\"'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and c == ",":
            close()
            i += 1
            continue
        elif depth == 0 and (c in ">+~" or c in _CSS_SPACE):
            # Spaces before a comma or the end close the compound, no
            # combinator.
            rest = css[i:].lstrip(_CSS_SPACE)
            if "".join(bare).strip(_CSS_SPACE) and rest[:1] not in ("", ","):
                found.clear()
        elif depth == 0 and c == ":":
            name, after = _pseudo_at(css, i)
            arg = None
            if name in names and css[after : after + 1] == "(":
                arg = _call_argument(css, after + 1)
            if arg is not None:
                found.append((name, arg[0]))
                i = arg[1]
                continue
        bare.append(c)
        i += 1
    close()
    return out


def _top_text_pseudos(css: str, nested: bool = False) -> int:
    """How many of Playwright's text pseudo-classes ``css`` names outside
    quotes and every function: those :func:`_css_text_branches` reads,
    and those of a compound before a combinator, which it drops. With
    ``nested``, those inside a function too (``main:has(span:text-is("No
    rows"))``), whose element is not the one the selector returns."""
    names = ("has-text", "text-is", "text-matches", "text")
    count, depth, i, quote = 0, 0, 0, ""
    while i < len(css):
        c = css[i]
        if c == "\\":
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth = max(0, depth - 1)
        elif (depth == 0 or nested) and c == ":":
            name, after = _pseudo_at(css, i)
            count += name in names and css[after : after + 1] == "("
        i += 1
    return count


#: The engines an empty-list marker may use: those whose every ask of an
#: element's text :data:`_EMPTY_ALONE_JS` reads as shown, or that ask none,
#: but none the Playwright installed refuses (:data:`_PW_REFUSED_ENGINES`:
#: ``text:light`` from 1.58 on). Any other (``xpath=``, ``role=``, every
#: ``internal:`` one) could match on text no one sees: a hidden "No rows"
#: beside a shown "Loading".
_MARKER_ENGINES = frozenset(
    {
        "css",
        "css:light",
        "text",
        "text:light",
        "nth",
        "visible",
        *(
            f"{name}{light}"
            for name in ("id", "data-testid", "data-test-id", "data-test")
            for light in ("", ":light")
        ),
    }
    - _PW_REFUSED_ENGINES
)


def _css_marker_branches(selector: str) -> list[list[Any]] | None:
    """A marker selector that is one CSS part whose text pseudo-classes
    all sit in the last compound of their branch, none inside a function,
    each ``:has-text`` or ``:text-is`` (which hold for an element whose
    text holds, children's or not, as Playwright matches them) or
    ``:text-matches`` (which holds, as Playwright matches it, only for an
    element none of whose children's text matches too: its ask marked
    ``self``), as its branches
    ``[css, asks]`` (:func:`_css_text_branches`, :func:`_pseudo_ask`), for
    :data:`_EMPTY_ALONE_JS` to match in the task it looks in:
    ``.mark:has-text("No rows")`` is ``.mark`` saying "No rows". None for
    any other: ``main:has-text("x") p`` (an ask of ``main``, not of the
    ``p`` matched), ``:text`` (the smallest element holding it) or an ask
    not read here, or one whose comments cannot be taken out
    (:func:`_css_uncommented`)."""
    parts = _selector_parts(_visible_bare(selector))
    if len(parts) != 1 or parts[0][0] != "css" or parts[0][3]:
        return None
    # The part is trimmed once, as Playwright trims it; its body after
    # "css=" is never trimmed again: a U+00A0 there is a name character
    # ("css=\u00a0.flag" matches no .flag).
    body = _css_uncommented(parts[0][1].strip(_CSS_SPACE))
    if body is None:
        return None
    branches = _css_text_branches(body)
    found = [p for _css, ps in branches for p in ps]
    if not found or len(found) != _top_text_pseudos(body, nested=True):
        return None
    if any(name == "text" for name, _arg in found):
        return None

    def ask_of(name: str, arg: str) -> list[str] | None:
        # :text-matches holds, as Playwright matches it, only for the
        # smallest element whose text matches: none of whose children's
        # does ("self").
        ask = _pseudo_ask(name, arg)
        return [*ask, "self"] if ask and name == "text-matches" else ask

    out = [[css, [ask_of(*p) for p in ps]] for css, ps in branches]
    if any(a is None for _css, asks in out for a in asks) or not all(
        css for css, _asks in out
    ):
        return None
    # Each branch matched as the body of a css= part: trimmed by nothing
    # more (a leading U+00A0 stays a name character), and one that a text
    # pseudo-class taken out leaves ending in a character JavaScript trims
    # but CSS keeps (".flag\u00a0:has-text(...)" is ".flag\u00a0", which
    # matches no .flag) ends in its escape, which no trim takes.
    return [["css=" + _css_kept_end(css), asks] for css, asks in out]


def _css_kept_end(css: str) -> str:
    """``css`` with the characters it ends in that JavaScript's trim
    takes but CSS reads (a U+00A0, a U+3000: :data:`_JS_TRIM` past
    :data:`_CSS_SPACE`) written as six-digit escapes, the same characters
    to CSS: as the body of a part Playwright trims, ``.flag\u00a0`` stays
    ``.flag\u00a0``. One already escaped (a backslash before it) is that
    escape."""
    end = len(css)
    while end and css[end - 1] in _JS_TRIM and css[end - 1] not in _CSS_SPACE:
        end -= 1
    head, tail = css[:end], css[end:]
    if not tail:
        return css
    if (len(head) - len(head.rstrip("\\"))) % 2:
        head = head[:-1]
    return head + "".join(f"\\{ord(c):06x}" for c in tail)


def _call_argument(css: str, start: int) -> tuple[str, int] | None:
    """The argument of a CSS function whose ``(`` ends just before
    ``start``, up to its matching ``)`` outside quotes, and the index past
    that ``)``; None for one never closed."""
    depth, i, quote = 1, start, ""
    while i < len(css):
        c = css[i]
        if quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c == "\\":
            i += 1
        elif c in "\"'":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return css[start:i], i + 1
        i += 1
    return None


def _visible_bare(selector: str) -> str:
    """``selector`` without the ``>> visible=true`` parts it ends with: a
    look in one task (:data:`_EMPTY_ALONE_JS`) takes only what shows, so
    ``#empty:checked >> visible=true`` is the CSS ``#empty:checked``, and
    ``text=No rows >> visible=true`` the text query, matched there. Only
    a part Playwright reads as visible=true (:func:`_selector_parts`), its
    body exactly ``true``: ``visible= true`` asks for what is hidden, left
    to Playwright."""
    parts = _selector_parts(selector)
    keep = len(parts)
    while keep > 1 and parts[keep - 1][:2] == ("visible", "true"):
        keep -= 1
    if keep == len(parts):
        return selector
    return selector[: selector.rindex(">>", 0, parts[keep][2])]


def _text_engine(selector: str) -> list[str] | None:
    """A selector that is one Playwright text query alone (``text=...``,
    ``text:light=...``, ``internal:text=...`` or a bare quoted string), as
    ``[how, text, flags]`` (:func:`_text_query`, ``"light"`` after it for
    ``text:light``, which matches no element in a shadow root below where
    it looks) for :data:`_EMPTY_ALONE_JS` to match as
    Playwright does, in the task it looks in: ``runs`` (quoted: some run of
    text right in the element), ``exact`` (``internal:text`` quoted: all of
    it), ``contains`` (any case) or ``regex``. None for any other selector,
    or one Playwright refuses (left to Playwright, to raise its error). Its
    one part and body as Playwright takes them (:func:`_selector_parts`):
    ``text= "Invoice row"`` asks for the quotes too."""
    parts = _selector_parts(selector)
    if len(parts) != 1 or parts[0][0] not in _TEXT_ENGINES:
        return None
    return _text_ask(parts[0][0], parts[0][1])


#: The text engines :data:`_EMPTY_ALONE_JS` matches as Playwright does
#: (none the Playwright installed refuses: :data:`_PW_REFUSED_ENGINES`).
_TEXT_ENGINES = tuple(
    n for n in ("text", "text:light", "internal:text") if n not in _PW_REFUSED_ENGINES
)


def _text_ask(name: str, body: str) -> list[str] | None:
    """A text engine's query (:func:`_text_query`), ``"light"`` after it
    for ``text:light``."""
    text = _text_query(body, name == "internal:text")
    return text + ["light"] if text is not None and name == "text:light" else text


#: Playwright's engines whose body is itself a selector, as a JSON string
#: (``internal:has="text=No rows"``).
_NESTING_ENGINES = frozenset(
    (
        "internal:has",
        "internal:has-not",
        "internal:and",
        "internal:or",
        "internal:chain",
    )
)


def _refuse_unported(selector: str) -> None:
    """Halt ``STALE_PAGE`` for a selector holding an engine the Playwright
    installed refuses (:data:`_PW_REFUSED_ENGINES`: ``text:light`` from
    1.58 on), anywhere in it: in any ``>>`` part or in a selector nested in
    one (:data:`_NESTING_ENGINES`, ``div >> internal:has="text:light=No
    rows"``), before Playwright itself is asked to match it: every look
    refuses it alike, never one with Playwright's raw error. A nested
    selector no JSON string holds, which Playwright cannot read either,
    is refused alike."""
    for name, body, *_rest in _selector_parts(selector):
        refused = name in _PW_REFUSED_ENGINES
        if not refused and name in _NESTING_ENGINES:
            try:
                nested = json.loads(body)
            except ValueError:
                nested = None
            refused = not isinstance(nested, str)
            if not refused:
                _refuse_unported(nested)
        if refused:
            raise Escalation(
                "STALE_PAGE", "the selector uses an engine this Playwright refuses"
            )


def _text_chain(selector: str) -> list[list[Any]] | None:
    """A selector of two or more parts, each CSS, a text query, ``nth=`` or
    ``visible=true`` (:func:`_selector_parts`), as the steps
    :data:`_EMPTY_ALONE_JS` matches it by in the task it looks in, as
    Playwright does: ``["css", body]``, ``["text", [how, text,
    flags]]`` (:func:`_text_ask`), ``["nth", index]``, ``["visible"]``:
    ``main >> text=No rows`` is read as ``text=No rows`` is, by what shows
    of it. None for one part, a capture, any other engine (``role=``,
    XPath), a ``visible=`` not ``true`` or an ``nth=`` not a whole number:
    left to Playwright."""
    parts = _selector_parts(selector)
    if len(parts) < 2 or parts[0][0] not in ("css", *_TEXT_ENGINES):
        return None
    steps: list[list[Any]] = []
    for name, body, _start, capture in parts:
        if capture:
            return None
        if name == "css" and body.strip(_CSS_SPACE):
            steps.append(["css", body.strip(_CSS_SPACE)])
        elif name in _TEXT_ENGINES:
            text = _text_ask(name, body)
            if text is None:
                return None
            steps.append(["text", text])
        elif name == "nth" and re.fullmatch(r"-?[0-9]+", body):
            steps.append(["nth", int(body)])
        elif (name, body) == ("visible", "true"):
            steps.append(["visible"])
        else:
            return None
    return steps


#: Where text is set in a box, for a reader with :data:`_LOOK_JS`:
#: ``measured(text, ps)`` its width in style ``ps`` (a canvas measuring
#: it), ``cssLength(v, basis)`` a computed length read exactly, its percent
#: of ``basis`` (null past reading), and ``inset(text, ps, width)`` how far
#: right of its content box's left edge its one line is drawn (null past
#: reading).
_TEXT_PLACE_JS = r"""
  // How wide text is set in a pseudo-element's style ps, a canvas measuring
  // it: no Range measures generated text.
  const canvas = document.createElement('canvas').getContext('2d');
  const measured = (text, ps) => {
    canvas.font = ps.font
      || `${ps.fontStyle} ${ps.fontWeight} ${ps.fontSize} ${ps.fontFamily}`;
    return canvas.measureText(text).width
      + text.length * (parseFloat(ps.letterSpacing) || 0)
      + (text.split(' ').length - 1) * (parseFloat(ps.wordSpacing) || 0);
  };
  // The content width of an inline-block one sized in CSS; null for any
  // other, as wide as its text.
  const setWidth = ps => {
    const set = parseFloat(ps.width);
    if (!/^inline-/.test(ps.display) || !Number.isFinite(set)) return null;
    return ps.boxSizing !== 'border-box' ? set : Math.max(0, set
      - ['paddingLeft', 'paddingRight', 'borderLeftWidth', 'borderRightWidth']
        .reduce((n, k) => n + (parseFloat(ps[k]) || 0), 0));
  };
  const textWidth = (text, ps) => setWidth(ps) ?? measured(text, ps);
  // How far right of its content box's left edge the text is drawn, as
  // CSS sets its one line: its text-indent narrows the line at its start,
  // and its alignment (text-align-last, the line being the last, else
  // text-align; justify is start) places it in what is left, start-aligned
  // when it overflows: a "From" set right in a 150px ::before indented
  // 90px still ends at the box's right end. An indent in percent is of the
  // box's own content width (the one value Chromium leaves in percent):
  // 40% of a 250px ::before is 100px. Chromium gives a computed length and
  // percent as written in CSS math, simplified: "8px", "40%",
  // "calc(40% + 1px)", "min(40%, 1px)", "clamp(0px, 1px, 40%)", "min(10%,
  // 1% + 5px)". cssLength reads one exactly, its percent of basis, or null
  // for any syntax, unit or function it cannot (round(), a keyword): an
  // indent past knowing places the text nowhere, Unreadable, never 0.
  const cssLength = (v, basis) => {
    const src = String(v || '').trim();
    const toks = [];
    const rx = /\s*(?:((?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)(px|%)?|(calc|min|max|clamp)\(|([()+\-*/,]))/giy;
    let at = 0;
    while (at < src.length) {
      rx.lastIndex = at;
      const m = rx.exec(src);
      if (!m) return null;
      at = rx.lastIndex;
      if (m[1] !== undefined) {
        const n = parseFloat(m[1]);
        const unit = (m[2] || '').toLowerCase();
        toks.push({num: unit === '%' ? n / 100 * basis : n, len: !!unit});
      } else if (m[3]) {
        toks.push({fn: m[3].toLowerCase()});
      } else {
        toks.push({op: m[4]});
      }
      if (/^\s*$/.test(src.slice(at))) break;
    }
    let i = 0;
    const peek = () => toks[i] || {};
    const fail = () => { throw cssLength; };
    // A sum of terms of one kind (lengths with lengths, numbers with
    // numbers); a term a product, a number times either, or over a number.
    const sum = () => {
      let a = product();
      while (peek().op === '+' || peek().op === '-') {
        const op = toks[i++].op, b = product();
        if (a.len !== b.len) fail();
        a = {num: op === '+' ? a.num + b.num : a.num - b.num, len: a.len};
      }
      return a;
    };
    const product = () => {
      let a = factor();
      while (peek().op === '*' || peek().op === '/') {
        const op = toks[i++].op, b = factor();
        if (op === '*') {
          if (a.len && b.len) fail();
          a = {num: a.num * b.num, len: a.len || b.len};
        } else {
          if (b.len || b.num === 0) fail();
          a = {num: a.num / b.num, len: a.len};
        }
      }
      return a;
    };
    const args = () => {
      const out = [sum()];
      while (peek().op === ',') {
        i++;
        out.push(sum());
      }
      if (peek().op !== ')') fail();
      i++;
      if (out.some(x => x.len !== out[0].len)) fail();
      return out;
    };
    const factor = () => {
      const t = toks[i++] || fail();
      if ('num' in t) return t;
      if (t.op === '(') {
        const a = sum();
        if (peek().op !== ')') fail();
        i++;
        return a;
      }
      if (t.op === '-' && 'num' in peek()) {
        const a = factor();
        return {num: -a.num, len: a.len};
      }
      if (!t.fn) fail();
      if (t.fn === 'calc') {
        const [a, ...rest] = args();
        if (rest.length) fail();
        return a;
      }
      const xs = args(), len = xs[0].len, ns = xs.map(x => x.num);
      if (t.fn === 'min') return {num: Math.min(...ns), len};
      if (t.fn === 'max') return {num: Math.max(...ns), len};
      if (ns.length !== 3) fail();
      return {num: Math.max(ns[0], Math.min(ns[1], ns[2])), len};
    };
    try {
      const out = sum();
      if (i !== toks.length || (!out.len && out.num !== 0) || !Number.isFinite(out.num)) {
        return null;
      }
      return out.num;
    } catch (e) {
      if (e === cssLength) return null;
      throw e;
    }
  };
  // How far in the text starts, or null when past knowing: "hanging"
  // indents every line but the first, read as no known indent; each-line
  // indents this one line as the first. A content width given (width) is
  // the box's, whatever its display.
  const inset = (text, ps, width = null) => {
    const rtl = ps.direction === 'rtl';
    const tw = measured(text, ps);
    const ti = String(ps.textIndent || '0px').replace(/\s+each-line\s*$/, '');
    // A box sized by its text is as wide as the text and the indent with
    // its percent of nothing (as it is sized): one a min(), max() or
    // clamp() of percent and pixels sets is past knowing there.
    const set = width ?? setWidth(ps);
    if (set === null && /\b(min|max|clamp)\(/i.test(ti)) return null;
    const fixed = cssLength(ti, 0);
    if (fixed === null) return null;
    const cw = set ?? Math.max(0, tw + fixed);
    const indent = cssLength(ti, cw);
    if (indent === null) return null;
    const last = ps.textAlignLast.replace(/^-webkit-/, '');
    let align = last !== 'auto' ? last : ps.textAlign.replace(/^-webkit-/, '');
    if (align === 'justify' || align === 'match-parent') align = 'start';
    // How much of the free room is put before the text, from its start.
    const share = align === 'center' ? 0.5
      : align === 'end' || align === (rtl ? 'left' : 'right') ? 1 : 0;
    const free = Math.max(0, cw - indent - tw);
    return rtl ? cw - indent - tw - share * free : indent + share * free;
  };
"""


#: Whether a box sets up a formatting context of its own (``ownContext(st,
#: el)``, its computed style ``st``), as CSS generates boxes: one rule
#: for where a float may push a dialog's generated text aside
#: (:data:`_MODAL_READ_JS`) and where what shows between two lines of
#: wrapped text is looked for (``wrapCuts``, :data:`_EMPTY_ALONE_JS`).
#: Needs ``flatParent``.
_OWN_CONTEXT_JS = r"""
  // Whether a box sets up a formatting context of its own, as CSS
  // generates boxes, its display read keyword by keyword ("flow-root
  // list-item", "block flow"): display: contents (no box at all) never
  // does; an absolute or fixed one does (blockified: an inline too), as
  // does a flow-root, inline-block, flex, grid, a table, its cell or
  // caption, whatever keyword is beside it; and a block container (block,
  // flow, list-item and nothing inline) that is a multi-column container
  // (a column count or width: "columns: 1" too, on a box whose content the
  // browser lays out in columns: a button, an output, a form control or a
  // replaced element lays out none), or has overflow other than visible
  // or clip, or layout or paint containment, which set up nothing on an
  // inline box; and a column spanner (column-span: all) in a multi-column
  // container, the nearest one above it, through ordinary block wrappers:
  // never past one that keeps it from spanning (spanKept), as Chromium
  // lays it out. No float inside one that does reaches a line outside it.
  const OWN_CONTEXT = /^(flow-root|inline-block|flex|inline-flex|grid|inline-grid|table|inline-table|table-cell|table-caption)$/;
  const BLOCK_CONTAINER = /^(block|flow|list-item)$/;
  const keywords = st => String(st.display).split(/[ \t\r\n\f]+/).filter(Boolean);
  const blockContainer = st => keywords(st).every(k => BLOCK_CONTAINER.test(k));
  const NO_COLUMNS = new Set(['button', 'output', 'select', 'textarea', 'input', 'img',
    'video', 'audio', 'iframe', 'canvas', 'embed', 'marquee', 'meter', 'progress']);
  const multicol = (st, el) => blockContainer(st) && !NO_COLUMNS.has(el.localName)
    && (st.columnCount !== 'auto' || st.columnWidth !== 'auto');
  // A box between a spanner and a multi-column container above it that
  // keeps it from spanning, as Chromium (125 and 149 alike) lays it out:
  // one of its own context or no block container, a float, or one
  // transformed (transform, translate, rotate, scale, perspective,
  // offset-path, transform-style: preserve-3d), filtered (filter,
  // backdrop-filter), with layout, paint or size containment (contain:
  // style or inline-size spans), a will-change naming one of those (never
  // opacity, contents, position, clip-path, mask, ...), a size container
  // type (size, inline-size: a scroll-state one spans, as Chromium 149
  // lays it out), or content-visibility: a spanner in it spans nothing.
  const MOVED = ['transform', 'translate', 'rotate', 'scale', 'perspective', 'filter',
    'backdropFilter', 'webkitBackdropFilter', 'offsetPath'];
  const SPAN_CONTAIN = /^(layout|paint|size|strict|content)$/;
  const SPAN_WILL = /^(transform|translate|rotate|scale|perspective|filter|backdrop-filter|contain|transform-style|offset-path)$/;
  const SPAN_CONTAINER = /^(size|inline-size|block-size)$/;
  const tokens = v => String(v || '').split(/[\s,]+/).filter(Boolean);
  const spanKept = (us, up) => !blockContainer(us) || ownContext(us, up)
    || us.float !== 'none' || MOVED.some(k => us[k] && us[k] !== 'none')
    || us.transformStyle === 'preserve-3d'
    || tokens(us.willChange).some(t => SPAN_WILL.test(t))
    || tokens(us.contain).some(t => SPAN_CONTAIN.test(t))
    || tokens(us.containerType).some(t => SPAN_CONTAINER.test(t))
    || (us.contentVisibility || 'visible') !== 'visible';
  const ownContext = (st, el) => {
    const ks = keywords(st);
    if (ks.includes('contents')) return false;
    if (/^(absolute|fixed)$/.test(st.position) || ks.some(k => OWN_CONTEXT.test(k))) {
      return true;
    }
    if (!blockContainer(st)) return false;
    if (multicol(st, el)
        || [st.overflowX, st.overflowY].some(o => o !== 'visible' && o !== 'clip')
        || /\b(layout|paint|strict|content)\b/.test(st.contain || '')) {
      return true;
    }
    if (st.columnSpan !== 'all') return false;
    for (let up = flatParent(el); up && up.nodeType === 1; up = flatParent(up)) {
      const us = getComputedStyle(up);
      if (keywords(us).includes('contents')) continue;
      if (multicol(us, up)) return true;
      if (spanKept(us, up)) return false;
    }
    return false;
  };
"""

#: Whether, in one task, the empty marker shows and no item does, each
#: given as ``[selector, text, strict, chain]``, both matched here, in
#: this task, never by elements an earlier query found: a row shown since
#: a "Loading" page was looked at is shown. A selector that is one
#: Playwright text query (``text``, :func:`_text_engine`) is matched as
#: Playwright matches it; a marker one by its text as shown. A marker
#: given ``strict`` (its selector ended ``>> visible=true``) is held to
#: Playwright's visible=true too. A chain of CSS and text queries
#: (``chain``, :func:`_text_chain`) is matched part by part, each ``nth=``
#: where it is, a marker's text steps by their text as shown. A marker
#: that is one CSS selector with text pseudo-classes in its last compounds
#: (``bare``, :func:`_css_marker_branches`) is matched branch by branch and
#: held to say it as shown. Any other marker is matched as Playwright
#: matches it (:data:`_PW_QUERY_JS`) only while no text predicate took part
#: (``pqAsked``): what a hidden element's text says never ends a list. An
#: item is matched as Playwright matches it, or as a person reads it: none
#: is missed. :data:`_NOT_CSS` for a selector no task can match.
_EMPTY_ALONE_JS = (
    "([empty, item, bare]) => {"
    + _LOOK_JS
    + _TEXT_PLACE_JS
    + _OWN_CONTEXT_JS
    + """
  const NOT_CSS = {};
  const spaces = t => t.replace(/["""
    + _PW_DROPPED_JS
    + """]/g, '').trim().replace(/\\s+/g, ' ');
  // Text as Playwright's text engine takes it from the DOM: all of an
  // element's text (open shadow roots too) and each run of text right in
  // it; nothing of a script, style or noscript, or of the head; a button
  // or submit input's value. Read as shown (seen), as a person reads it: a
  // reset input's value too, and nothing of an element not rendered
  // (hidden, display: none, a template) or painted at opacity 0 (its own,
  // or an opacity(0) filter), nor text set visibility: hidden or with no
  // ink (inked: a clear color, no shadow or stroke): "No rows" in two
  // hidden, faded or clear spans beside a shown "Loading" is none of it.
  const caches = [new Map(), new Map(), new Map()], eagerCaches = [null, new Map(), new Map()];
  const skipped = e => ['SCRIPT', 'NOSCRIPT', 'STYLE', 'TEMPLATE'].includes(e.nodeName)
    || !!(e.ownerDocument.head && e.ownerDocument.head.contains(e));
  const unseen = e => {
    const s = getComputedStyle(e);
    return s.display === 'none' || s.contentVisibility === 'hidden'
      || (s.display !== 'contents'
        && (parseFloat(s.opacity) <= 0 || filterZero(s.filter)));
  };
  // Text is painted in the style of the element it renders in, in the
  // flat tree: a node slotted into a shadow root renders in its slot, not
  // its light-DOM parent, and in each box between that slot and its host
  // (nested slots too), which a walk of the light tree never meets: "No
  // rows" slotted into a clear or faded slot shows nothing.
  const slotUnseen = n => {
    const root = n.getRootNode();
    for (let a = domSlot(n); a && a.getRootNode() !== root; a = flatParent(a)) {
      if (unseen(a)) return true;
    }
    return false;
  };
  // Under a clip-path, a clip or a mask (masked: which shownText does not
  // cut by), what shows of text is not known: none of it is taken to show.
  // A display: contents element makes no box for one to cut.
  const shaped = new Map();
  const cutOut = e => {
    if (!e || e.nodeType !== 1) return false;
    if (!shaped.has(e)) {
      const s = getComputedStyle(e);
      shaped.set(e, (s.display !== 'contents' && masked(s)) || cutOut(flatParent(e)));
    }
    return shaped.get(e);
  };
  const seenText = c => {
    const p = flatParent(c);
    if (!p) return true;
    const s = getComputedStyle(p);
    return s.visibility === 'visible' && inked(s) && !slotUnseen(c) && !cutOut(p);
  };
  // A node's children as Playwright's text engine walks them (its light
  // children, its shadow root after them), or, seen, as rendered: the flat
  // tree (flatKids), a host's shadow root alone, a slot's assigned nodes
  // alone (its fallback only with none): "No rows" in a host's light DOM
  // no slot takes, or in a slot's fallback beside an assigned "Loading",
  // shows nothing; and a text node only the characters of it left inside
  // every clip around it (shownText): "LoadingNo rows" clipped to 7ch
  // shows "Loading".
  // Seen 'light' (a text:light marker), only the light tree it matches
  // in, as rendered: a host's light children a slot takes, in the order
  // its shadow tree renders those slots (painted), never its shadow
  // root's own text, so "No rows" painted there never says it for the
  // host, and "No " and "rows" slotted in reverse paint "rows No". Shadow
  // text that shows between two of them parts them (APART): "No " and
  // "rows" in two slots with "pending" painted between say "No pending
  // rows", never "No rows".
  const APART = {};
  const SEP = '\\u0000';
  const unslotted = n => {
    const p = domParentNode(n);
    return !!(p && domShadowRoot(p) && !domSlot(n));
  };
  // A child read in pieces: each text node in it (through wrappers,
  // display: contents ones too, each wrapper held to show as a read of it
  // would be) placed by its own box, the child itself where it is read
  // whole (text, a value, a slot, a shadow host, a wrapper that shows
  // nothing): one span whose "No" and "rows" paint apart, shadow
  // "pending" set between them, is never one piece. Its text nodes (deep)
  // are read as an element's text, never in the reader's own runs.
  const pieces = (c, deep) => {
    if (c.nodeType !== 1 || c.shadowRoot || c.localName === 'input'
        || c.localName === 'slot' || skipped(c) || unseen(c) || slotUnseen(c)) {
      return [[c, c]];
    }
    const got = [];
    for (const k of c.childNodes) {
      if (k.nodeType === 3) {
        deep.add(k);
        got.push([k, k]);
      } else if (k.nodeType === 1) {
        got.push(...pieces(k, deep));
      }
    }
    return got;
  };
  // Node n's children, in pieces, and every other text shown in scope
  // (APART), in the order they paint: for a host (scope itself) its light
  // children a slot takes among its shadow tree's text; for a display:
  // contents element, which has no box of its own, its children among the
  // text of the nearest box around it, where a flex order may set text
  // from outside it between two of its own. Shadow "pending" last in the
  // DOM but set between "No" and "rows" by a flex order parts them all
  // the same, as does a box that paints something other than text there
  // (drawsApart: an <input type="button" value="pending">, an image, a
  // ::before). Each by where its boxes sit (one with none kept where the
  // one before it ends), by line, then across it as scope's direction
  // reads. What shows apart from n's own is read once per scope in a look
  // (leaves), and held there once, each box as one interval among the
  // lines (ranked): 800 display: contents wrappers in one box walk it
  // once, not once each; and whether any shows between two of n's own is
  // a few binary searches (painted), never a look at each: 6,400 wrappers
  // of two pieces each ("Item <b>X</b>") read in O(n log n).
  // A display: contents element has no box, but its ::before or ::after
  // content renders in the box around it, where a flex or grid order may
  // set it anywhere among the rest, at a place no script can measure:
  // UNPLACED, it parts every two pieces of the scope's text it is not
  // under (shadow "Pending" set by order: 1 between "No " and "rows").
  // Only content none or normal makes no box: any other, "" too, makes
  // one, which draws when shown (displayed, visible, above opacity 0, no
  // opacity(0) filter on it or on a box around it) and it holds text (a
  // string or attr() with some, a quote, a counter) or an image, or its
  // box paints (a background, an SVG background reading "Pending", a
  // border, a shadow or an outline) at a size not 0 (one not set, auto,
  // may be any) or past its box. Content of strings, attr() and
  // no-open-quote or no-close-quote alone is all a script can read the
  // text of: open-quote with quotes "Pending" "End" draws "Pending".
  // A ::before or ::after set out of the box it renders in (positioned,
  // floated, on an offset path or transformed), one spilling past it (a
  // negative margin, or a margin or size reaching out of a box that clips
  // nothing), or one on a box with no area, paints where no box of the page
  // says, over any text at all: OVERLAID, every line of a scope it is in
  // or near set apart (an absolute "Pending" from an empty <span>, an
  // ancestor or a header beside a flow-root parts its wrapped "No rows").
  // One in flow, inside a box with area, is that box, whether or not the
  // box itself is visible: a ::before set visibility: visible shows on a
  // hidden element.
  const DRAWN = /^(input|textarea|select|img|svg|canvas|video|meter|progress|iframe|object|embed)$/;
  const UNPLACED = {}, OVERLAID = {};
  const fadedUp = e => {
    for (let p = e; p; p = flatParent(p)) {
      const s = getComputedStyle(p);
      if (s.display !== 'contents' && (parseFloat(s.opacity) <= 0 || filterZero(s.filter))) {
        return true;
      }
    }
    return false;
  };
  const generated = (e, w) => {
    const s = getComputedStyle(e, w), c = s.content;
    if (!c || c === 'none' || c === 'normal' || s.display === 'none'
        || s.visibility !== 'visible' || !(parseFloat(s.opacity) > 0)
        || filterZero(s.filter) || fadedUp(e)) return false;
    const size = paintedSize(s);
    const sized = ['width', 'height'].every((d, k) => !/^[\\d.]+px$/.test(s[d])
      || size[k] > 0);
    // Read token by token (contentTokens): a url() or gradient draws, one
    // inside a string ("url(test)") is text.
    const tokens = contentTokens(c);
    if (tokens.some(t => IMAGE_FN.test(t.fn || '')) || paintsOutside(s)
        || (paintsBox(s) && sized)) return true;
    // Text alone from here: it draws only in ink (inked, at a font size
    // above 0), and only where some token draws a glyph that is not space.
    if (!inked(s) || !(parseFloat(s.fontSize) > 0)) return false;
    return quoteText(e, w, s, tokens).some(t => t === null || !!t.trim());
  };
  // The text each token of e's ``w`` content draws, null where it cannot
  // be read (a counter's digits, a function not known here): each string,
  // each attr() value, and each quote as the depth it is set at takes it
  // from its quotes (quoteDepth): open-quote draws the pair of that depth
  // (the last pair past them), close-quote the pair of the depth it
  // closes, and nothing at depth 0; the no- forms draw nothing. quotes
  // "" "End" open with nothing at any depth.
  const IMAGE_FN = /^(-webkit-)?(url|image|image-set|cross-fade|element|[\\w-]*gradient)$/;
  const quoteText = (e, w, s, tokens) => {
    const pairs = [];
    if (s.quotes === 'auto') pairs.push(['\\u201c', '\\u201d'], ['\\u2018', '\\u2019']);
    else if (s.quotes !== 'none') {
      const q = contentTokens(s.quotes).filter(t => 'str' in t).map(t => t.str);
      for (let k = 0; k + 1 < q.length; k += 2) pairs.push([q[k], q[k + 1]]);
    }
    const pair = d => pairs[Math.min(d, pairs.length - 1)];
    let depth = null;
    const at = () => (depth === null ? (depth = quoteDepth(e, w)) : depth);
    return tokens.map(t => {
      if ('str' in t) return t.str;
      if (t.fn === 'attr') {
        const name = /^\\s*([-\\w]+)/.exec(t.args);
        return name ? e.getAttribute(name[1]) || '' : '';
      }
      if (/^counters?$/.test(t.fn || '')) {
        const style = t.args.split(',').map(a => a.trim()).pop();
        return /^none$/i.test(style) && t.args.includes(',') ? '' : null;
      }
      if (t.fn) return null;
      if (t.ident === 'open-quote' || t.ident === 'no-open-quote') {
        const d = at();
        depth = d + 1;
        return t.ident === 'open-quote' && pairs.length ? pair(d)[0] : '';
      }
      if (t.ident === 'close-quote' || t.ident === 'no-close-quote') {
        const d = at();
        if (d === 0) return '';
        depth = d - 1;
        return t.ident === 'close-quote' && pairs.length ? pair(d - 1)[1] : '';
      }
      return null;
    });
  };
  // The quote depth at which e's ``w`` content starts: every open-quote
  // and no-open-quote laid out before it in the flat tree raises it, every
  // close-quote and no-close-quote lowers it but never below 0 (the
  // nesting the page's quotes take). The page is walked once per look,
  // only when a quote is asked of.
  let depths = null;
  const quoteDepth = (e, w) => {
    if (!depths) {
      depths = new Map();
      let d = 0;
      const step = (el, which) => {
        depths.set(el, Object.assign(depths.get(el) || {}, {[which]: d}));
        const ps = getComputedStyle(el, which), pc = ps.content;
        if (!pc || pc === 'none' || pc === 'normal' || ps.display === 'none') return;
        for (const t of contentTokens(pc)) {
          if (/^(no-)?open-quote$/.test(t.ident || '')) d++;
          else if (/^(no-)?close-quote$/.test(t.ident || '') && d > 0) d--;
        }
      };
      const stack = [[document.documentElement, false]];
      while (stack.length) {
        const [el, done] = stack.pop();
        if (done) {
          step(el, '::after');
          continue;
        }
        if (getComputedStyle(el).display === 'none') continue;
        step(el, '::before');
        stack.push([el, true]);
        const kids = [...flatKids(el)].filter(k => k.nodeType === 1);
        for (let k = kids.length - 1; k >= 0; k--) stack.push([kids[k], false]);
      }
    }
    const got = depths.get(e);
    return got && got[w] !== undefined ? got[w] : 0;
  };
  const movedOut = (e, w) => {
    const ps = getComputedStyle(e, w);
    return ps.position !== 'static' || ps.float !== 'none'
      || (!!ps.offsetPath && ps.offsetPath !== 'none')
      || [ps.transform, ps.translate, ps.rotate, ps.scale].some(v => v && v !== 'none');
  };
  const SIDES = ['Top', 'Right', 'Bottom', 'Left'];
  // Whether e is set off its own place in flow: out of it (absolute,
  // fixed), offset, transformed or set on an offset path from it, or
  // pulled over what comes before or beside it by a negative margin. What
  // a box around it lays out in flow (its ::before) is then laid out apart
  // from e no longer.
  const offFlow = e => {
    const s = getComputedStyle(e);
    if (s.display === 'contents') return false;
    if (s.position === 'absolute' || s.position === 'fixed') return true;
    if (s.position !== 'static'
      && SIDES.some(d => parseFloat(s[d.toLowerCase()]) || 0)) return true;
    if (SIDES.some(d => parseFloat(s['margin' + d]) < 0)) return true;
    if (s.offsetPath && s.offsetPath !== 'none') return true;
    return [s.transform, s.translate, s.rotate, s.scale].some(v => v && v !== 'none');
  };
  // Whether e's ``w`` content draws past its own box, unclipped: set off
  // it by a negative margin, set in lines lower than its font, or its text
  // laid out (measured: each line its content holds, wrapped where its
  // white-space wraps it) wider or, line by line, taller than the box it
  // is sized to (height: 0 lays out nothing and paints "Pending" on what
  // follows; "Pending" held 20px wide in one line paints 47px past it).
  // A box sized by what it holds (an inline one, or one whose size is its
  // text's: a "+" or "*" blockified in a flex or grid box, an inline-block
  // one) holds it all. Content whose text is not read (a counter, an
  // image, vertical text) spills only from a box set to no room at all.
  // Content drawing no glyph ("", one collapsed space: a status dot, a
  // divider, a border caret) lays no line out past anything. Its text
  // wraps in the box's width even where only its overflow-y is visible
  // ("Top Pending" 40px wide under overflow-x: clip is two lines), and
  // its first line is set in from its start by its text-indent: "Pending"
  // indented 40px in a 70px box paints 37px past it; one outdented past
  // its start's padding and border paints before it.
  const inkOut = (e, w) => {
    const ps = getComputedStyle(e, w);
    if (SIDES.some(d => parseFloat(ps['margin' + d]) < 0)) return true;
    const openX = ps.overflowX === 'visible', openY = ps.overflowY === 'visible';
    const font = parseFloat(ps.fontSize), line = parseFloat(ps.lineHeight);
    const tokens = contentTokens(ps.content);
    const parts = tokens.some(t => IMAGE_FN.test(t.fn || ''))
      || !/^horizontal/.test(ps.writingMode || 'horizontal-tb')
      ? [null] : quoteText(e, w, ps, tokens);
    const unread = parts.some(t => t === null);
    if (!unread && (!(font > 0) || !parts.join('').trim())) return false;
    if (openY && line < font) return true;
    const room = (v, a, b) => {
      const n = parseFloat(v);
      if (!Number.isFinite(n)) return null;
      return ps.boxSizing !== 'border-box' ? n : n - [`padding${a}`, `padding${b}`,
        `border${a}Width`, `border${b}Width`].reduce((t, k) => t + (parseFloat(ps[k]) || 0), 0);
    };
    const wrapW = room(ps.width, 'Left', 'Right');
    const wide = openX ? wrapW : null;
    const high = openY ? room(ps.height, 'Top', 'Bottom') : null;
    if (wide === null && high === null) return false;
    if (unread) return (wide !== null && wide <= 0) || (high !== null && high <= 0);
    // An inline box (no set width) takes no text-indent.
    const indent = wrapW === null ? 0 : cssLength(ps.textIndent, wrapW);
    if (indent === null) return true;
    const start = ps.direction === 'rtl' ? 'Right' : 'Left';
    if (openX && -indent > (parseFloat(ps['padding' + start]) || 0)
      + (parseFloat(ps[`border${start}Width`]) || 0) + 1) return true;
    let text = parts.join('');
    if (ps.textTransform === 'uppercase') text = text.toUpperCase();
    else if (ps.textTransform === 'lowercase') text = text.toLowerCase();
    const ws = ps.whiteSpace;
    const breaks = /^(pre|pre-wrap|pre-line|break-spaces)$/.test(ws);
    const spaces = /^(pre|pre-wrap|break-spaces)$/.test(ws);
    const wraps = ps.textWrapMode ? ps.textWrapMode !== 'nowrap' : !/^(nowrap|pre)$/.test(ws);
    const split = /anywhere|break-word/.test(ps.overflowWrap || '')
      || /break-all|break-word/.test(ps.wordBreak || '');
    const fits = wrapW === null ? Infinity : wrapW + 1;
    // The first line's indent, 0 once it is set.
    let lead = indent, lines = 0, widest = 0;
    const set = t => {
      const n = measured(t, ps) + lead;
      lead = 0;
      if (split && n > fits && wrapW > 0) {
        lines += Math.ceil(n / wrapW);
        widest = Math.max(widest, wrapW);
      } else {
        lines++;
        widest = Math.max(widest, n);
      }
    };
    for (let hard of (breaks ? text.split('\\n') : [text])) {
      if (!spaces) hard = hard.replace(/[ \\t\\n]+/g, ' ').trim();
      if (!wraps || wrapW === null) {
        set(hard);
        continue;
      }
      let cur = null;
      for (const word of hard.split(' ')) {
        const next = cur === null ? word : `${cur} ${word}`;
        if (cur === null || measured(next, ps) + lead <= fits) cur = next;
        else {
          set(cur);
          cur = word;
        }
      }
      set(cur || '');
    }
    // A normal line is never lower than its font.
    const lh = Number.isFinite(line) ? line : font;
    return (wide !== null && widest > wide + 1) || (high !== null && lines * lh > high + 1);
  };
  const spills = (e, gen) => {
    if (gen.some(w => inkOut(e, w))) return true;
    // The page's root and body overflow into the viewport, which scrolls
    // them: a tall page is no spill.
    const doc = e.ownerDocument;
    if (e === doc.documentElement || e === doc.body) return false;
    const s = getComputedStyle(e);
    if (s.overflowX !== 'visible' && s.overflowY !== 'visible') return false;
    if (/paint|strict|content/.test(s.contain)) return false;
    return e.scrollWidth > e.clientWidth || e.scrollHeight > e.clientHeight;
  };
  const drawsApart = e => {
    if (skipped(e) || unseen(e) || slotUnseen(e) || cutOut(e)) return null;
    const gen = ['::before', '::after'].filter(w => generated(e, w));
    if (getComputedStyle(e).display === 'contents') {
      return gen.some(w => movedOut(e, w)) ? OVERLAID : gen.length ? UNPLACED : null;
    }
    // Rendered at all (no display: none or opacity 0 around it): visibility
    // is the element's own, which its ::before may set back to visible.
    if (e.checkVisibility && !e.checkVisibility({checkOpacity: true})) return null;
    const shown = getComputedStyle(e).visibility === 'visible'
      && (!e.checkVisibility || e.checkVisibility({checkVisibilityCSS: true}));
    const r = e.getBoundingClientRect(), area = r.width > 0 && r.height > 0;
    if (gen.length && (!area || gen.some(w => movedOut(e, w)) || spills(e, gen))) {
      return OVERLAID;
    }
    return ((shown && DRAWN.test(e.localName)) || gen.length) && area ? [r] : null;
  };
  // Every box a node is laid out in, each line of wrapped text its own:
  // "Status Pending" wrapped onto two rows sits on both.
  const placedBox = new Map();
  const boxOf = n => {
    if (!placedBox.has(n)) {
      range.selectNodeContents(n);
      const rs = [...range.getClientRects()].filter(r => r.width > 0 || r.height > 0)
        .map(r => ({top: r.top, bottom: r.bottom, left: r.left, right: r.right}));
      placedBox.set(n, rs.length ? rs : null);
    }
    return placedBox.get(n);
  };
  const scoped = new Map();
  const leaves = scope => {
    let got = scoped.get(scope);
    if (got) return got;
    // Every node in scope's flat tree in order, each with its DOM parent
    // and the end of what is under it; and those that show apart from a
    // read of n's own (text that shows, a box drawsApart), with their box.
    const all = [], at = new Map(), apart = [], byParent = new Map();
    const walk = node => {
      for (const c of flatKids(node)) {
        const entry = {c, parent: domParentNode(c), end: 0, i: all.length};
        at.set(c, entry.i);
        all.push(entry);
        if (!byParent.has(entry.parent)) byParent.set(entry.parent, []);
        byParent.get(entry.parent).push(entry);
        if (c.nodeType === 3 && seenText(c) && shownText(c).trim()) {
          apart.push({i: entry.i, box: boxOf(c), text: true});
        } else if (c.nodeType === 1) {
          const drawn = drawsApart(c);
          if (drawn === UNPLACED || drawn === OVERLAID) {
            apart.push({i: entry.i, box: null, unplaced: true, moved: drawn === OVERLAID});
          } else if (drawn) {
            apart.push({i: entry.i, box: drawn.map(r => ({top: r.top, bottom: r.bottom,
              left: r.left, right: r.right}))});
          }
          walk(c);
        }
        entry.end = all.length;
      }
    };
    walk(scope);
    got = {all, at, apart, byParent};
    scoped.set(scope, got);
    return got;
  };
  // The first entry of apart (in walk order) at or past walk index i.
  const apartFrom = (apart, i) => {
    let lo = 0, hi = apart.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (apart[mid].i < i) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  };
  // Lines made of text alone, the shortest boxes first: one crossing no
  // line (by more than 1px) starts one, held to its own band for good;
  // one crossing a single line joins it, never stretching it; one
  // crossing two or more joins none. No box ever bridges two lines: an
  // 80px/90px "1" beside "No", "Pending" and "rows" in three 30px grid
  // rows leaves them three, and a "1" crossing the rows of "No " and
  // "Pending", then a taller "2" crossing "Pending" and "rows", leave "No "
  // and "rows" two lines apart. The lines crossed are counted by two
  // Fenwick trees (tops, bottoms), the one joined found by its rank:
  // O(n log n), no line ever spliced into place.
  const makeLines = rects => {
    const num = (a, b) => a - b;
    const height = r => r.bottom - r.top;
    const order = [...rects].sort((p, q) => height(p) - height(q) || p.top - q.top);
    const tops = [...new Set(rects.map(r => r.top))].sort(num);
    const bottoms = [...new Set(rects.map(r => r.bottom))].sort(num);
    const fenwick = n => {
      const t = new Array(n + 1).fill(0);
      return {
        add: i => { for (i++; i <= n; i += i & -i) t[i]++; },
        // How many are set at indices below i.
        below: i => { let c = 0; for (; i > 0; i -= i & -i) c += t[i]; return c; },
        // The index of the k-th set (from 0).
        kth: k => {
          let at = 0;
          for (let step = 1 << Math.floor(Math.log2(n)); step; step >>= 1) {
            if (at + step <= n && t[at + step] <= k) { at += step; k -= t[at]; }
          }
          return at;
        },
      };
    };
    const byTop = fenwick(tops.length), byBottom = fenwick(bottoms.length);
    const atTop = new Map(), lines = [], lineOf = new Map();
    for (const r of order) {
      // Lines this one crosses by more than 1px: past those whose bottom is
      // within 1px of its top, before those whose top is within 1px of its
      // bottom.
      const k0 = byBottom.below(countBefore(bottoms, r.top + 1, num, true));
      const k1 = byTop.below(countBefore(tops, r.bottom - 1, num));
      if (k1 <= k0) {
        const line = {top: r.top, bottom: r.bottom}, ti = countBefore(tops, r.top, num);
        byTop.add(ti);
        byBottom.add(countBefore(bottoms, r.bottom, num));
        if (!atTop.has(ti)) atTop.set(ti, []);
        atTop.get(ti).push(line);
        lines.push(line);
        lineOf.set(r, line);
      } else if (k1 - k0 === 1) {
        const ti = byTop.kth(k0);
        lineOf.set(r, atTop.get(ti)[k0 - byTop.below(ti)]);
      }
    }
    lines.sort((p, q) => p.top - q.top || p.bottom - q.bottom);
    lines.forEach((line, k) => { line.k = k; });
    return {lines, lineOf};
  };
  // Where a box sits among the lines, as an interval: on lines s0 to s1
  // (its own line; else every one it crosses; else, crossing none, a half
  // step before the next), across lo to hi as scope's direction reads.
  const placer = ({lines, lineOf}, rtl) => {
    const fromLine = top => countBefore(lines, top, (l, t) => (l.bottom - 1 <= t ? -1 : 1));
    const toLine = bottom => countBefore(lines, bottom, (l, b) => (l.top + 1 < b ? -1 : 1));
    return b => {
      const lo = rtl ? -b.right : b.left, hi = rtl ? -b.left : b.right;
      const line = lineOf.get(b);
      if (line) return {s0: line.k, s1: line.k, lo, hi};
      const k0 = fromLine(b.top), k1 = toLine(b.bottom);
      return k1 > k0 ? {s0: k0, s1: k1 - 1, lo, hi} : {s0: k0 - 0.5, s1: k0 - 0.5, lo, hi};
    };
  };
  // Boxes placed as intervals (placer), each held once however many lines
  // it crosses, counted by where they lie against two pieces of text: an
  // n / 40 1px SVGs across n lines are n / 40 intervals, never one entry
  // a line. Counts are binary searches over sorted ends, by line and
  // across it, and, for boxes across many lines on a piece's own line,
  // over Fenwick trees of sorted ends (O(log^2 n)).
  const boxIndex = ps => {
    const num = (a, b) => a - b;
    const cnt = (list, v, eq) => (list ? countBefore(list, v, num, eq) : 0);
    const sorted = (list, f) => list.map(f).sort(num);
    const grouped = (list, key, val) => {
      const m = new Map();
      for (const x of list) {
        if (!m.has(x[key])) m.set(x[key], []);
        m.get(x[key]).push(x[val]);
      }
      for (const v of m.values()) v.sort(num);
      return m;
    };
    const tall = ps.filter(x => x.s0 < x.s1), flat = ps.filter(x => x.s0 === x.s1);
    const s0s = sorted(ps, x => x.s0), s1s = sorted(ps, x => x.s1);
    const loAt = grouped(ps, 's0', 'lo'), hiAt = grouped(ps, 's1', 'hi');
    const flatLo = grouped(flat, 's0', 'lo'), flatHi = grouped(flat, 's0', 'hi');
    // How many tall boxes have key below k (or at it, with kEq) and val
    // below v (or at it, with vEq), built once asked.
    const dominance = {};
    const dom = (key, val) => {
      const name = key + val;
      if (!dominance[name]) {
        const pts = tall.map(x => [x[key], x[val]]).sort((p, q) => p[0] - q[0]);
        const keys = pts.map(x => x[0]), bit = [null];
        for (let i = 1; i <= pts.length; i++) {
          bit.push(pts.slice(i - (i & -i), i).map(x => x[1]).sort(num));
        }
        dominance[name] = (k, kEq, v, vEq) => {
          let c = 0;
          for (let i = cnt(keys, k, kEq); i > 0; i -= i & -i) c += cnt(bit[i], v, vEq);
          return c;
        };
      }
      return dominance[name];
    };
    // Those set on line k (to it from before, with lo <= x: one starting
    // where the piece does paints over it) or, past it, at the end of line
    // k (from it on, with hi > y).
    const startsAt = (k, x) => cnt(loAt.get(k), x, true);
    const endsAt = (k, y) => {
      const list = hiAt.get(k);
      return list ? list.length - cnt(list, y, true) : 0;
    };
    return {
      count: ps.length,
      // Before a piece starting at x on line k: on a line above, or on
      // its line starting before it.
      before: (k, x) => cnt(s0s, k) + startsAt(k, x),
      // After a piece ending at y on line k: on a line below, or on its
      // line ending past it.
      after: (k, y) => ps.length - cnt(s1s, k, true) + endsAt(k, y),
      // Between a piece ending at y on line ka and one starting at x on
      // a later line kb: on a line between (or across from one to the
      // other), past y on ka, or before x on kb.
      across: (ka, y, kb, x) => cnt(s0s, kb) - cnt(s1s, ka, true) + endsAt(ka, y)
        + startsAt(kb, x),
      // Between a piece ending at y and one starting at x on line k:
      // across k, reaching past y and starting before x (a box whose
      // left edge sits 1px before "No " but reaches past it into the gap
      // to "rows" is between them). With x before y (the two overlap),
      // across their middle.
      on: (k, y, x) => {
        if (x < y) y = x = (x + y) / 2;
        const spanLo = dom('s0', 'lo')(k, true, x, false) - dom('s1', 'lo')(k, false, x, false);
        const spanHi = dom('s0', 'hi')(k, true, y, true) - dom('s1', 'hi')(k, false, y, true);
        return cnt(flatLo.get(k), x) - cnt(flatHi.get(k), y, true)
          + (tall.length ? spanLo - spanHi : 0);
      },
    };
  };
  // Every placed entry of scope's apart (one with a box), each box of it
  // (each line of wrapped text) placed among the lines as an interval
  // (placer) and held in one index (boxIndex); ``place`` places any box
  // among them; ``loose`` holds the walk indices of the entries with no
  // place (UNPLACED, or text with no box), which part any two pieces they
  // are not under. Across a line as rtl reads (scope's direction unless
  // given: wrapped text reads in its own, a dir="rtl" <div> in a
  // left-to-right root's context right to left).
  const ranked = (scope, rtl = getComputedStyle(scope).direction === 'rtl') => {
    const got = leaves(scope);
    if (!got.ranked) got.ranked = {};
    if (got.ranked[rtl]) return got.ranked[rtl];
    const loose = [], frags = [];
    for (const x of got.apart) {
      if (!x.box) loose.push(x.i);
      else for (const b of x.box) frags.push([b, !!x.text]);
    }
    const place = placer(makeLines(frags.filter(f => f[1]).map(f => f[0])), rtl);
    const placedOf = x => (x.box || []).filter(b => b.right > b.left && b.bottom > b.top)
      .map(place);
    got.ranked[rtl] = {place, placedOf, loose, index: boxIndex(got.apart.flatMap(placedOf))};
    return got.ranked[rtl];
  };
  const cmpKey = (p, q) => p[0] - q[0] || p[1] - q[1] || p[2] - q[2];
  // How many of a sorted list fall before ``at`` (``key`` gets it of
  // each): with ``after``, how many at or before it.
  const countBefore = (list, at, key, after = false) => {
    let lo = 0, hi = list.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      const c = key(list[mid], at);
      if (c < 0 || (after && c === 0)) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  };
  const painted = (n, scope) => {
    const {at, apart, byParent} = leaves(scope);
    const {place, placedOf, loose, index} = ranked(scope);
    const deep = new Set(), own = [], spans = [];
    // What is under n: the walk index spans of its children, joined where
    // they meet (one span for siblings walked in a row).
    for (const {c, i, end} of byParent.get(n) || []) {
      const last = spans[spans.length - 1];
      if (last && last[1] === i) last[1] = end;
      else spans.push([i, end]);
      for (const [piece] of pieces(c, deep)) {
        own.push({c: piece, i: at.has(piece) ? at.get(piece) : i});
      }
    }
    const mine = i => spans.some(([a, b]) => i >= a && i < b);
    const first = spans.length ? apartFrom(apart, spans[0][0]) : apart.length;
    const past = spans.length ? apartFrom(apart, spans[spans.length - 1][1]) : first;
    // Each of n's own placed among the lines (place) from where its first
    // box starts to where its last ends (a piece wrapped onto two lines
    // ends on the second), one with none kept where the one before it ends
    // (the nearest shown apart before it, for the first); sorted by where
    // it starts.
    let prev = null;
    if (own.length && !boxOf(own[0].c)) {
      for (let k = apartFrom(apart, own[0].i) - 1; k >= 0 && !prev; k--) {
        const box = apart[k].box;
        if (!mine(apart[k].i) && box) prev = place(box[box.length - 1]);
      }
    }
    for (const o of own) {
      const box = boxOf(o.c);
      o.start = box ? place(box[0]) : prev;
      prev = box ? place(box[box.length - 1]) : prev;
      o.end = prev;
      o.key = o.start ? [o.start.s0, o.start.lo, o.i] : null;
    }
    // One with no box at all paints before every one with one.
    const order = (p, q) => !p.key || !q.key
      ? (p.key === q.key ? p.i - q.i : p.key ? 1 : -1) : cmpKey(p.key, q.key);
    own.sort(order);
    // What shows apart from n's own: whether one falls between two of n's
    // own (or before the first, after the last) is all a read takes of it,
    // as any run of them parts n's text once. One with no place, not
    // under n, falls between any two. The rest are counted by where they
    // lie (boxIndex), every box of them as one interval, those under n
    // counted alike and taken out: what lies between two of n's own is a
    // few binary searches, never a look at each.
    const underLoose = spans.reduce((t, [a, b]) => t + countBefore(loose, b, (v, w) => v - w)
      - countBefore(loose, a, (v, w) => v - w), 0);
    const looseOut = loose.length > underLoose;
    const mineBoxes = [];
    let mineCount = 0;
    for (let k = first; k < past; k++) {
      if (!mine(apart[k].i)) continue;
      mineCount++;
      mineBoxes.push(...placedOf(apart[k]));
    }
    const ours = boxIndex(mineBoxes);
    const shows = count => count(index) - count(ours) > 0;
    const between = (a, b) => {
      if (looseOut) return true;
      if (b && !b.start) return false;
      if (!b) return shows(a.end ? ix => ix.after(a.end.s1, a.end.hi) : ix => ix.count);
      if (!a || !a.end) return shows(ix => ix.before(b.start.s0, b.start.lo));
      const ka = a.end.s1, kb = b.start.s0, y = a.end.hi, x = b.start.lo;
      if (ka === kb) return shows(ix => ix.on(ka, y, x));
      return ka < kb && shows(ix => ix.across(ka, y, kb, x));
    };
    const others = apart.length > mineCount;
    const got = [];
    if (!own.length) {
      if (others) got.push(APART);
    } else {
      if (between(null, own[0])) got.push(APART);
      own.forEach((o, k) => {
        if (k && between(own[k - 1], o)) got.push(APART);
        got.push(o.c);
      });
      if (between(own[own.length - 1], null)) got.push(APART);
    }
    got.deep = deep;
    return got;
  };
  // Whether element e lays out the lines in it apart from the boxes
  // around it, so no float outside it reaches them: it sets up a
  // formatting context of its own (ownContext), is a float (blockified),
  // is skipped by content-visibility (laid out contained), or is a flex or
  // grid item (the nearest box around it a flex or grid box). The page's
  // root is one.
  const linesApart = e => {
    const st = getComputedStyle(e);
    if (ownContext(st, e)) return true;
    if (keywords(st).some(k => k === 'contents' || k === 'inline')) return false;
    if (st.float !== 'none' || /^(auto|hidden)$/.test(st.contentVisibility || '')) return true;
    const box = boxAround(e);
    return !box || keywords(getComputedStyle(box))
      .some(k => /^(inline-)?(flex|grid)$|^-webkit-(inline-)?box$/.test(k));
  };
  // Every shown box of the page (leaves of its root) with its walk index,
  // grouped by height (each group boxes up to h tall, sorted by top), so
  // the boxes crossing a band are found by a binary search a group: no
  // context looks at every box of the page. The walk indices of those
  // with no place (UNPLACED, OVERLAID) are kept apart (page.unplaced).
  const pageBoxes = page => {
    if (!page.boxes) {
      const groups = new Map();
      page.unplaced = page.apart.filter(x => x.unplaced);
      for (const x of page.apart) {
        for (const b of x.box || []) {
          if (!(b.right > b.left && b.bottom > b.top)) continue;
          const k = Math.max(0, Math.ceil(Math.log2(b.bottom - b.top)));
          if (!groups.has(k)) groups.set(k, []);
          groups.get(k).push({b, i: x.i});
        }
      }
      page.boxes = [...groups].map(([k, list]) => {
        list.sort((p, q) => p.b.top - q.b.top);
        return {h: 2 ** k, list, tops: list.map(p => p.b.top)};
      });
    }
    return page.boxes;
  };
  // Boxes from outside formatting context scope that paint over its text
  // (an absolute "Pending" from the page set over a flow-root's lines):
  // each shown box of the page neither in scope nor around it that crosses
  // scope's box or a line of text in it (text overflowing scope, or moved
  // out of it by an offset or a transform, is painted there), placed among
  // scope's lines as rtl reads (ranked) and held in one index, once a scope
  // and direction. One with no place (UNPLACED: a display: contents
  // element's ::before) outside scope paints in the box around it, held
  // as that box, unless OVERLAID (positioned or transformed, absolute
  // anywhere, or on a box with no area), when it may paint over any of it:
  // ``unbounded``, every line set apart; one on scope or a box around it
  // too. Scope the page's root, only its own OVERLAID ::before
  // (html::before) is.
  const overScope = (scope, rtl) => {
    const got = leaves(scope);
    if (!got.over) got.over = {};
    if (got.over[rtl]) return got.over[rtl];
    let top = scope;
    for (let p = flatParent(top); p && p.nodeType === 1; p = flatParent(p)) top = p;
    const boxes = [];
    const page = top !== scope ? leaves(top) : null;
    const si = page ? page.at.get(scope) : undefined;
    // The page's root, scope itself too: its html::before set anywhere.
    let unbounded = drawsApart(top) === OVERLAID;
    if (si !== undefined) {
      const end = page.all[si].end, sr = scope.getBoundingClientRect();
      const r = {top: sr.top, bottom: sr.bottom, left: sr.left, right: sr.right};
      for (const x of got.apart) {
        for (const b of (x.text && x.box) || []) {
          r.top = Math.min(r.top, b.top);
          r.bottom = Math.max(r.bottom, b.bottom);
          r.left = Math.min(r.left, b.left);
          r.right = Math.max(r.right, b.right);
        }
      }
      const crosses = b => b.bottom > r.top && b.top < r.bottom && b.right > r.left
        && b.left < r.right;
      const groups = pageBoxes(page);
      for (const {i, moved} of page.unplaced) {
        if (i > si && i < end) continue;
        const el = page.all[i].c;
        unbounded = unbounded || moved;
        const around = boxAround(el), b = around && around.getBoundingClientRect();
        if (b && crosses(b)) boxes.push({top: b.top, bottom: b.bottom, left: b.left, right: b.right});
      }
      for (const {h, list, tops} of groups) {
        for (let j = countBefore(tops, r.top - h, (v, w) => v - w);
          j < list.length && list[j].b.top < r.bottom; j++) {
          const {b, i} = list[j];
          if ((i >= si && i < end) || (i < si && page.all[i].end >= end)) continue;
          if (crosses(b)) boxes.push(b);
        }
      }
      for (const b of flowGen(scope, false)) if (crosses(b)) boxes.push(b);
    }
    got.over[rtl] = boxIndex(boxes.map(ranked(scope, rtl).place));
    got.over[rtl].unbounded = unbounded;
    return got.over[rtl];
  };
  // The box of each element from p up that generates content in flow (its
  // ::before, the body's, the root's), with what overflows it, once a box
  // around what it holds is set off its place in flow (``off``, or offFlow
  // from p up: an absolute "No rows", or one moved by a relative offset, a
  // transform or a negative margin): that content is laid out apart from
  // it no longer, and paints anywhere in the box or what overflows it. A
  // grid's generated content set in a cell an item from p up is set in
  // (either placed in the grid, not auto-placed: both at grid-area 1 / 1)
  // stacks on that item, inside the grid's box alone.
  const PLACED = ['gridRowStart', 'gridRowEnd', 'gridColumnStart', 'gridColumnEnd'];
  const placed = s => PLACED.some(k => s[k] && s[k] !== 'auto');
  const stacked = (p, c, w) => /^(inline-)?grid$/.test(getComputedStyle(p).display)
    && (placed(getComputedStyle(c)) || placed(getComputedStyle(p, w)));
  const flowGen = (p, off) => {
    const out = [];
    for (let c = null; p && p.nodeType === 1; c = p, p = flatParent(p)) {
      if (['::before', '::after'].some(w => generated(p, w)
        && (off || (c && stacked(p, c, w))))) {
        const pr = p.getBoundingClientRect();
        out.push({top: pr.top, left: pr.left,
          bottom: pr.top + Math.max(pr.height, p.scrollHeight),
          right: pr.left + Math.max(pr.width, p.scrollWidth)});
      }
      off = off || offFlow(p);
    }
    return out;
  };
  // The line boxes of text node c, wrapped onto lines, that something
  // shown sets apart from the line before (shownText's cuts): what shows
  // between two of its lines in the formatting context they are laid out
  // in (linesApart: a float of the box around their <div>, or in the
  // block before it, reaches them; a column of a flex box beside them
  // does not), and any box from outside it painting over it (overScope),
  // each line placed and counted as two pieces are (ranked), c and the
  // boxes around it taken out. A float "Pending" at the end of "No "'s
  // line, before "rows" on the next, parts them; nothing between leaves
  // them whole.
  const wrapCuts = c => {
    const box = (boxOf(c) || []).filter(b => b.right > b.left && b.bottom > b.top);
    if (box.length < 2) return null;
    let scope = flatParent(c);
    while (scope && scope.nodeType === 1 && !linesApart(scope)) {
      const p = flatParent(scope);
      if (!p || p.nodeType !== 1) break;
      scope = p;
    }
    if (!scope || scope.nodeType !== 1) return null;
    const {at, apart} = leaves(scope);
    if (!at.has(c)) return null;
    const rtl = getComputedStyle(flatParent(c)).direction === 'rtl';
    const {place, placedOf, loose, index} = ranked(scope, rtl);
    const mine = [];
    let looseMine = 0, moved = null;
    for (let a = c; a && a !== scope; a = flatParent(a)) {
      if (a !== c && !moved && offFlow(a)) moved = a;
      const k = at.has(a) ? apartFrom(apart, at.get(a)) : apart.length;
      if (k < apart.length && apart[k].i === at.get(a)) {
        if (apart[k].box) mine.push(...placedOf(apart[k]));
        else if (!apart[k].moved) looseMine++;
      }
    }
    const ours = boxIndex(mine), over = overScope(scope, rtl);
    // A box between c and scope set off its place in flow (moved: "No
    // rows" in a <div> held 24px up) sets it on what each box around it
    // lays out in flow, scope's and those between too.
    const lifted = boxIndex(moved ? flowGen(flatParent(moved), true)
      .filter(g => box.some(b => b.bottom > g.top && b.top < g.bottom
        && b.right > g.left && b.left < g.right)).map(place) : []);
    const shows = count => count(index) - count(ours) + count(over) + count(lifted) > 0;
    const cuts = box.filter((b, j) => {
      if (!j) return false;
      if (loose.length > looseMine || over.unbounded) return true;
      const p = place(box[j - 1]), q = place(b);
      if (p.s1 === q.s0) return shows(ix => ix.on(p.s1, p.hi, q.lo));
      return p.s1 < q.s0 && shows(ix => ix.across(p.s1, p.hi, q.s0, q.lo));
    });
    return cuts.length ? cuts : null;
  };
  // The nearest element around n, in the tree it renders in, with a box.
  const boxAround = n => {
    let e = flatParent(n);
    while (e && e.nodeType === 1 && getComputedStyle(e).display === 'contents') {
      e = flatParent(e);
    }
    return e && e.nodeType === 1 ? e : null;
  };
  // Whether box b is drawn before box a in reading order (b the first a
  // node paints, a the last the node before it paints): on a line above,
  // or on the same line before it (left of it, right of it right to
  // left): a row-reverse flex box, a flex order or a float puts "rows"
  // before "No ".
  const range = document.createRange();
  const boxes = n => {
    range.selectNodeContents(n);
    const rs = [...range.getClientRects()].filter(r => r.width > 0 || r.height > 0);
    return rs.length ? [rs[0], rs[rs.length - 1]] : null;
  };
  const drawnBefore = (b, a, rtl) => {
    if (b.bottom <= a.top + 1) return true;
    if (b.top >= a.bottom - 1) return false;
    return rtl ? b.right > a.right + 1 : b.left < a.left - 1;
  };
  const kids = (n, seen) => seen === 'light' ? [...n.childNodes]
    : seen ? flatKids(n) : [...n.childNodes];
  // What a read of n takes, in order: seen 'light', a host's light
  // children as its shadow tree paints them (painted); seen, a display:
  // contents element's children (not a host's, not a slot's) as they
  // paint among the text of the box around it; else its kids.
  const readKids = (n, seen) => {
    if (seen === 'light' && n.shadowRoot) return painted(n, n);
    if (seen && n.nodeType === 1 && !n.shadowRoot && n.localName !== 'slot'
        && getComputedStyle(n).display === 'contents') {
      const scope = boxAround(n);
      if (scope) return painted(n, scope);
    }
    return kids(n, seen);
  };
  const domText = (root, seen = false, eager = false) => {
    const cache = (eager ? eagerCaches : caches)[seen === 'light' ? 2 : seen ? 1 : 0];
    let v = cache.get(root);
    if (v) return v;
    v = {full: '', runs: [], lazy: []};
    if (root.nodeType === 1 && (skipped(root) || (seen && (unseen(root) || unslotted(root))))) {
      // none
    } else if (root.localName === 'input' && (['submit', 'button'].includes(root.type)
        || (seen && root.type === 'reset'))) {
      // Its value read as shown is held to what text is (seenText): set
      // visibility: hidden, clear, clipped, masked or slotted where it
      // shows nothing, and its box all inside every clip around it (no
      // Range cuts a value by character): none of it shows else. Nor
      // does a value its own box clips: its line, as its text-indent and
      // alignment set it (inset), must lie inside its content box, a
      // "No rows" indented 500px out of an 80px button shows nothing, and
      // one set where it cannot be read shows nothing either. Set
      // vertically (writing-mode vertical-* or sideways-*), its line runs
      // down the box, held inside its content height: glyphs set upright
      // down it are past measuring here, and show nothing. Across its line
      // (its content height, set vertically its content width) the box
      // must hold the glyphs too: an 18px "No rows" in a box 1px across
      // shows no pixel of them, however long its line is.
      const outside = rs => {
        const px = k => parseFloat(rs[k]) || 0;
        const vertical = /^(vertical|sideways)-/.test(rs.writingMode);
        if (vertical && !rs.writingMode.startsWith('sideways')
            && rs.textOrientation === 'upright') {
          return true;
        }
        const across = vertical
          ? root.clientWidth - px('paddingLeft') - px('paddingRight')
          : root.clientHeight - px('paddingTop') - px('paddingBottom');
        if (across < px('fontSize') - 1) return true;
        const cw = vertical
          ? root.clientHeight - px('paddingTop') - px('paddingBottom')
          : root.clientWidth - px('paddingLeft') - px('paddingRight');
        const tw = measured(root.value, rs);
        const x = inset(root.value, rs, cw);
        return x === null || x < -1 || x + tw > cw + 1;
      };
      const hidden = () => {
        const rs = getComputedStyle(root);
        const clip = clipBox(root), [cl, ct, cr, cb] = clip;
        const r = root.getBoundingClientRect();
        return rs.visibility !== 'visible' || !inked(rs) || cutOut(root)
          || slotUnseen(root) || clip.quads.length > 0 || r.width <= 0
          || r.height <= 0 || r.left < cl || r.right > cr || r.top < ct
          || r.bottom > cb || outside(rs);
      };
      const value = seen && hidden() ? '' : root.value;
      v = {full: value, runs: value ? [value] : [], lazy: []};
    } else {
      // Seen, text is read as it paints: what is drawn apart (APART, or a
      // node drawn before the one read before it) is set apart by SEP, no
      // text, and parts the runs too: "No " and "rows" read in reverse
      // paint never say "No rows" together.
      const rtl = seen && root.nodeType === 1 && getComputedStyle(root).direction === 'rtl';
      let run = '', last = null;
      const apart = () => {
        v.full += SEP;
        if (run) v.runs.push(run);
        run = '';
      };
      const list = readKids(root, seen);
      const deep = list.deep || new Set();
      for (const c of list) {
        if (c === APART) {
          apart();
          continue;
        }
        let t = '', cut = null, lazy = [];
        if (c.nodeType === 3) {
          if (deep.has(c)) {
            if (run) v.runs.push(run);
            run = '';
          }
          cut = seen && seenText(c) ? wrapCuts(c) : null;
          const later = cut && !eager ? () => { lazy = [{n: c, at: 0, cuts: cut}]; } : null;
          t = !seen ? c.nodeValue || '' : seenText(c) ? shownText(c, cut, later) : '';
        } else if (c.nodeType !== 8) {
          if (run) v.runs.push(run);
          run = '';
          if (c.nodeType === 1 && !(seen && slotUnseen(c))) {
            ({full: t, lazy} = domText(c, seen, eager));
          }
        }
        if (seen && t.replace(/\\u0000/g, '').trim()) {
          const box = boxes(c);
          if (box && last && drawnBefore(box[0], last, rtl)) apart();
          if (box) last = box[1];
        }
        // Text read apart where it wraps about something shown (wrapCuts)
        // parts the runs there too.
        for (const x of lazy) {
          v.lazy.push({n: x.n, at: x.at + v.full.length, len: x.len || t.length, cuts: x.cuts});
        }
        (cut ? t.split(SEP) : [t]).forEach((p, j) => {
          if (j) apart();
          v.full += p;
          if (c.nodeType === 3 && !deep.has(c)) run += p;
        });
      }
      if (run) v.runs.push(run);
      if (!seen && root.shadowRoot) v.full += domText(root.shadowRoot).full;
    }
    // The pieces of it drawn together, each with some text.
    v.parts = v.full.split(SEP).filter(p => spaces(p));
    v.spaced = spaces(v.full);
    // Read with every wrapped line's cuts resolved (shownText, a character
    // at a time), for a query the lazy spans leave open (asks).
    v.eager = () => domText(root, seen, true);
    cache.set(root, v);
    return v;
  };
  // Whether text t asks (how, want, flags) holds, as Playwright's matches:
  // a regex with its flags as given, each test from the start of the text
  // (a g or y flag would skip a match after a hidden one), so a sticky y
  // still matches only there.
  const asks = ([how, want, flags]) => {
    const rx = how === 'regex' ? new RegExp(want, flags) : null;
    const test = t => {
      rx.lastIndex = 0;
      return rx.test(t);
    };
    // Held by text drawn together: one piece of it (v.parts), never two
    // set apart, joined.
    const pieces = t => (t.parts.length ? t.parts : ['']);
    const holds = t => how === 'regex' ? pieces(t).some(test)
      : how === 'runs' ? (!want && !t.runs.length) || t.runs.some(r => spaces(r) === want)
      : how === 'exact' ? t.parts.length <= 1 && spaces(pieces(t)[0]) === want
      : pieces(t).some(p => spaces(p).toLowerCase().includes(want.toLowerCase()));
    // Text with wrapped lines read whole (lazy: their cuts unresolved) is
    // read cut only where a cut may turn the answer, as cutting only ever
    // splits a piece: exact text (one piece equal to want, short) cut
    // holds only if whole it does; a run equal to want is in a run read
    // whole; a regex with no anchor, word edge, lookaround or sticky flag
    // matches a piece only if it matches the whole; and text holding want
    // holds it cut unless every place it does is cut (unparted, a few
    // ranges each). The rest is read cut a character at a time (eager).
    return t => {
      if (!t.lazy.length) return holds(t);
      const now = holds(t);
      if (how === 'exact') return now && holds(t.eager());
      if (how === 'runs') {
        return (now || t.runs.some(r => spaces(r).includes(want))) && holds(t.eager());
      }
      if (how === 'regex') {
        return (now || /[\\^$]|\\\\[bB]|\\(\\?<?[=!]/.test(want) || /y/.test(flags || ''))
          && holds(t.eager());
      }
      if (!now || !want) return now;
      const got = unparted(t, want.toLowerCase());
      return got === null ? holds(t.eager()) : got;
    };
  };
  // spaces(p), and for each character of it where it is in p.
  const DROPPED = new RegExp('["""
    + _PW_DROPPED_JS
    + """]');
  const spacedAt = p => {
    const keep = [];
    for (let i = 0; i < p.length; i++) if (!DROPPED.test(p[i])) keep.push(i);
    let a = 0, b = keep.length, out = '';
    const at = [];
    while (a < b && /\\s/.test(p[keep[a]])) a++;
    while (b > a && /\\s/.test(p[keep[b - 1]])) b--;
    for (let j = a; j < b; j++) {
      const ch = p[keep[j]];
      if (!/\\s/.test(ch)) {
        out += ch;
        at.push(keep[j]);
      } else if (!/\\s/.test(p[keep[j - 1]])) {
        out += ' ';
        at.push(keep[j]);
      }
    }
    return [out, at];
  };
  // The highest cut (index in sp.cuts) a character of sp's node from x to
  // y is set on, -1 for none: lines run down a node, so its last box's.
  const cutAts = new Map();
  const cutUpTo = (sp, x, y) => {
    if (y <= x) return -1;
    if (!cutAts.has(sp.n)) cutAts.set(sp.n, cutFinder(sp.n, sp.cuts));
    const cutAt = cutAts.get(sp.n);
    range.setStart(sp.n, x);
    range.setEnd(sp.n, y);
    let k = -1;
    for (const r of range.getClientRects()) {
      if (r.width > 0) k = Math.max(k, cutAt((r.left + r.right) / 2, (r.top + r.bottom) / 2));
    }
    return k;
  };
  // Whether a piece of t holds want (lowercase) in some place no cut of a
  // lazy span parts: a place from s to e is parted where a character of a
  // span inside it, past its first, sets on a cut above every character
  // before it in the span. Null when the piece's spaced text cannot be
  // mapped back (lowercase of another length).
  const unparted = (t, want) => {
    let start = 0, k = 0;
    for (const p of t.full.split(SEP)) {
      const end = start + p.length, spans = [];
      for (; k < t.lazy.length && t.lazy[k].at < end; k++) {
        if (t.lazy[k].at >= start) spans.push(t.lazy[k]);
      }
      const [norm, at] = spacedAt(p), low = norm.toLowerCase();
      if (low.length !== norm.length || norm !== spaces(p)) return null;
      for (let i = low.indexOf(want); i >= 0; i = low.indexOf(want, i + 1)) {
        const s = start + at[i], e = start + at[i + want.length - 1] + 1;
        if (!spans.some(sp => {
          const a = Math.max(s, sp.at) - sp.at, b = Math.min(e, sp.at + sp.len) - sp.at;
          if (b <= a) return false;
          const inside = s >= sp.at;
          return cutUpTo(sp, inside ? a + 1 : 0, b) > cutUpTo(sp, 0, inside ? a + 1 : 0);
        })) return true;
      }
      start = end + 1;
    }
    return false;
  };
  // The elements a text query matches, as Playwright's text engine: each
  // whose text holds and none of whose children's does, or, for a quoted
  // text= ('runs'), any whose own runs hold, children's or not; with seen,
  // its text as shown.
  const textMatches = (text, seen = false) => {
    const holds = asks(text);
    const read = n => domText(n, seen);
    return everything(document, []).filter(el => {
      if (skipped(el) || !holds(read(el))) return false;
      if (text[0] === 'runs') return true;
      for (const c of kids(el, seen)) {
        if (c.nodeType === 1 && holds(read(c))) return false;
      }
      return seen || !(el.shadowRoot && holds(read(el.shadowRoot)));
    });
  };
  // The elements a text query matches, read as shown with seen; for
  // text:light ("light") those Playwright's light engine matches, each
  // held to say it by its light tree as shown: an unslotted clear copy
  // beside "No rows" painted in the host's shadow root says nothing.
  const textPool = (text, seen) => {
    if (!seen || text[3] !== 'light') return textMatches(text, seen);
    const holds = asks(text);
    return textMatches(text).filter(el => holds(domText(el, 'light')));
  };
  // Whether el is one a text query (text) looking in sc may match: any, or
  // for text:light ("light"), one in sc's own tree, never in a shadow root
  // below it, as Playwright's light engines match.
  const lit = (text, sc) => el => text[3] !== 'light' || el.getRootNode() === sc.getRootNode();
  // What shows, and, for one that ended ">> visible=true" (strict), what
  // Playwright's visible=true takes too (pqVisible: its own box of some
  // size, so a 0x0 flag whose "Loading" overflows it is not).
  const pwFits = strict => el => shown(el) && (!strict || pqVisible(el));
  // A chain (main >> text=No rows >> nth=0) matched part by part as
  // Playwright matches it, in its order: its first part in the whole page,
  // each after it within each element the part before matched, one after
  // another: a CSS part as Playwright's own engine matches it (pqEngine),
  // never the element itself, a text query within it or it itself, both
  // through open shadow roots; visible=true its visible=true; nth= the one
  // at that place.
  const up = n => {
    const p = domParentNode(n);
    return p && domNodeType(p) === 11 ? domHost(p) : p;
  };
  const under = (el, scope, self) => {
    for (let n = self ? el : up(el); n; n = up(n)) if (n === scope) return true;
    return false;
  };
  // Seen, a chain with an nth= anywhere in it is matched as Playwright
  // matches it (its text queries by their raw text) through every step,
  // each nth= kept where it is, and each element it reaches kept only
  // when the path Playwright took to it paints every text step on it: the
  // element each text step took there, within one the step before took
  // on that path, says its text as shown. "main >> text=No rows >> i >>
  // nth=0" takes Playwright's first i, and holds it only when the "No
  // rows" it is under paints; "main >> text="No rows" >> nth=0 >> i"
  // holds an i only under the first "No rows", never one under a painted
  // "No rows" inside a clear one.
  const chained = (steps, seen) => {
    const raw = seen && steps.some(s => s[0] === 'nth');
    const ok = new Map();
    let els = null;
    // Each CSS step checked whole first (pqCss): one after a step that
    // matched nothing is refused all the same.
    for (const [kind, arg] of steps) if (kind === 'css') pqCss(arg);
    for (const [kind, arg] of steps) {
      if (kind === 'nth') {
        const at = arg < 0 ? els.length + arg : arg;
        els = at >= 0 && at < els.length ? [els[at]] : [];
      } else if (kind === 'visible') {
        els = els.filter(pqVisible);
      } else {
        const scopes = els;
        const self = kind === 'text';
        const pool = self ? textPool(arg, seen && !raw) : null;
        const next = new Set();
        for (const sc of scopes || [document]) {
          const found = self ? pool.filter(el => (!scopes || under(el, sc, true))
            && lit(arg, sc)(el)) : pqEngine('css', arg, sc);
          for (const el of found) next.add(el);
        }
        els = [...next];
        if (raw) {
          const says = self ? asks(arg) : null;
          for (const el of els) {
            const via = !scopes || scopes.some(sc => ok.get(sc) && under(el, sc, self));
            ok.set(el, via && (!says || says(domText(el, arg[3] === 'light' ? 'light' : true))));
          }
        }
      }
    }
    return raw ? els.filter(el => ok.get(el)) : els;
  };
  // A marker whose one CSS selector holds its text pseudo-classes only in
  // the last compound of each branch (bare: each branch's CSS without them
  // and its asks, from _css_marker_branches) is matched here, in this task,
  // as Playwright matches it (by its text as in the DOM; a 'self' ask, from
  // :text-matches, only where no child's text matches too) and held to say
  // it as shown, that same element, branch by branch: a hidden overlap of
  // marker and row is nothing beside a shown marker, and a painted span in
  // a main Playwright does not match never vouches for a clear one it does.
  const bareAny = strict => {
    const ok = pwFits(strict);
    return bare.some(([css, want]) => {
      pqAsked = false;
      const els = matching(css);
      return !pqAsked && els.some(el => ok(el) && want.every(a => {
        const holds = asks(a);
        if (!holds(domText(el)) || !holds(domText(el, true))) return false;
        if (a[3] !== 'self') return true;
        // As Playwright's :text-matches: no child of its matches too.
        for (const c of el.childNodes) {
          if (c.nodeType === 1 && holds(domText(c))) return false;
        }
        return !(el.shadowRoot && holds(domText(el.shadowRoot)));
      }));
    });
  };
  // The marker shows: by its text as shown where it asks text of what it
  // returns, else as Playwright matches it, no text predicate taking part.
  const marked = ([sel, text, strict, chain]) => {
    const ok = pwFits(strict);
    if (text) return textPool(text, true).some(el => lit(text, document)(el) && ok(el));
    pqAsked = false;
    if (chain) return chained(chain, true).some(ok) && !pqAsked;
    if (bare) return bareAny(strict);
    const els = matching(sel);
    return !pqAsked && els.some(ok);
  };
  // An item shows: as Playwright matches it, or as a person reads it.
  const itemShown = ([sel, text, strict, chain]) => {
    const ok = pwFits(strict);
    if (matching(sel).some(ok)) return true;
    if (text && textMatches(text, true).some(el => lit(text, document)(el) && ok(el))) {
      return true;
    }
    if (!chain) return false;
    try {
      return chained(chain, true).some(ok);
    } catch (e) {
      if (e !== NOT_CSS) throw e;
      return false;
    }
  };
  try {
    // The marker checked whole first, every >> part and every comma
    // branch with each argument (pqValid): a malformed regex in a later
    // branch is refused though an earlier branch matched, never passed
    // over because one did.
    for (const [name, body] of pqParts(empty[0])) pqValid(name, body);
    // Both looked at, whatever the marker shows: a selector no task can
    // match is never left unread.
    const shows = marked(empty), items = itemShown(item);
    return shows && !items;
  } catch (e) {
    if (e instanceof Unreadable) return 'openadapt:unreadable';
    if (e === NOT_CSS || e instanceof SyntaxError
        || (e instanceof DOMException && e.name === 'SyntaxError')) {
      return 'openadapt:not-css';
    }
    throw e;
  }
}
"""
)

#: The rendered text (:data:`_LOOK_JS`) of one element, or
#: :data:`_UNREADABLE`.
_RENDERED_JS = (
    "el => {"
    + _LOOK_JS
    + """
  try {
    return renderedText(el);
  } catch (e) {
    if (e instanceof Unreadable) return 'openadapt:unreadable';
    throw e;
  }
}
"""
)

#: For each element of each group given, the text it renders
#: (:data:`_LOOK_JS`) when it is shown, else null, all in one task;
#: :data:`_UNREADABLE` when text cannot be read.
_SHOWN_TEXTS_JS = (
    "groups => {"
    + _LOOK_JS
    + """
  try {
    return groups.map(els => els.map(el => shown(el) ? renderedText(el) : null));
  } catch (e) {
    if (e instanceof Unreadable) return 'openadapt:unreadable';
    throw e;
  }
}
"""
)

#: A dialog's nodes as a person reads them, all in one task: for each of
#: ``nodes`` (its prompt, title and option nodes) that shows, ``[text,
#: x, y, width, height, option, pieces, place]`` (null for one that does
#: not):
#: the text it renders (:data:`_LOOK_JS`), its box on screen (one with
#: none, ``display: contents``, takes the boxes its text renders in, else
#: the box it renders in: its warning is never dropped), whether it is or
#: is in one of ``options``, each text of it that shows as ``[text, x,
#: y]``, where it is drawn, and ``place``, its box's corner: these two
#: from the top left corner of dialog ``root`` (of the viewport with none),
#: so a scroll that brings an option into view moves none of them. Text the layout reorders (flex ``order``) is
#: read in the order drawn, down the screen and then across, ``::before``
#: and ``::after`` text among it where it is laid out (a "From" in a span's
#: ``::before`` drawn right of a "To" reads after it); with text no piece
#: places (a list marker), Unreadable. Then the
#: text each of ``options`` renders, read as drawn alike, null for one not
#: shown.
#: :data:`_UNREADABLE` when text cannot be read.
_MODAL_READ_JS = (
    "([nodes, options, root]) => {"
    + _LOOK_JS
    + _TEXT_PLACE_JS
    + _OWN_CONTEXT_JS
    + r"""
  // Where the dialog is: each place below is also taken from its top left
  // corner, which a scroll of the page moves with everything in it. A
  // dialog with no box of its own (display: contents, at 0,0 wherever the
  // page is scrolled) takes the top left corner of the boxes its content
  // renders in, which move with it: scrolled with the page, or held still
  // in a fixed overlay as the page scrolls under it.
  const rootBox = root ? root.getBoundingClientRect() : null;
  const contentCorner = () => {
    const range = document.createRange();
    range.selectNodeContents(root);
    const rs = [...range.getClientRects()].filter(q => q.width > 0 || q.height > 0);
    return rs.length ? {left: Math.min(...rs.map(q => q.left)),
      top: Math.min(...rs.map(q => q.top))}
      : {left: -window.scrollX, top: -window.scrollY};
  };
  const origin = !rootBox ? {left: 0, top: 0}
    : rootBox.width > 0 || rootBox.height > 0 ? rootBox : contentCorner();
  const box = el => {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) return [r.left, r.top, r.width, r.height];
    const range = document.createRange();
    range.selectNodeContents(el);
    const rs = [...range.getClientRects()].filter(q => q.width > 0 && q.height > 0);
    if (rs.length) {
      const l = Math.min(...rs.map(q => q.left)), t = Math.min(...rs.map(q => q.top));
      return [l, t, Math.max(...rs.map(q => q.right)) - l,
        Math.max(...rs.map(q => q.bottom)) - t];
    }
    const b = boxed(el);
    const q = (b || el).getBoundingClientRect();
    return [q.left, q.top, q.width, q.height];
  };
  // How far child c of el is drawn from where it is laid out: its relative
  // offset; null when it is moved otherwise (sticky, or transformed), past
  // knowing.
  const displaced = c => {
    if (c.nodeType !== 1) return [0, 0];
    const s = getComputedStyle(c);
    if (s.position === 'sticky' || [s.transform, s.translate, s.rotate, s.scale]
      .some(v => v && v !== 'none')) return null;
    if (s.position !== 'relative') return [0, 0];
    const off = (a, b) => s[a] !== 'auto' ? parseFloat(s[a]) || 0
      : s[b] !== 'auto' ? -(parseFloat(s[b]) || 0) : 0;
    return [off('left', 'right'), off('top', 'bottom')];
  };
  const placed = (text, ps, width = null) => {
    const x = inset(text, ps, width);
    if (x === null) throw new Unreadable('text-indent past reading');
    return x;
  };
  // Whether text set in a box of style st, on a line w wide (null: as wide
  // as its text), breaks onto two lines or more: wider, past its own
  // indent, than the line, where it may wrap (BREAKS: a space, a hyphen, a
  // slash or any other mark between words, a zero-width space or soft
  // hyphen, a script set without spaces; or a style that breaks words
  // anywhere). A "From East" or "From-East" in a 5ch ::after is two lines,
  // read in no order here: Unreadable. An inline box (own false) is set
  // on its element's line, whose indent is no part of its own.
  const BREAKS = /[^\p{L}\p{N}\p{M}]|[\p{sc=Han}\p{sc=Hira}\p{sc=Kana}\p{sc=Hang}\p{sc=Thai}\p{sc=Laoo}\p{sc=Khmr}\p{sc=Mymr}]/u;
  // The content width a box of style st is set to, laid out in any display
  // but inline (a block ::after 5ch wide wraps in its 5ch, not in its
  // button's 300px); null for an inline one, as wide as its line.
  const boxWidth = st => {
    const set = parseFloat(st.width);
    if (st.display === 'inline' || !Number.isFinite(set)) return null;
    return st.boxSizing !== 'border-box' ? set : Math.max(0, set
      - ['paddingLeft', 'paddingRight', 'borderLeftWidth', 'borderRightWidth']
        .reduce((n, k) => n + (parseFloat(st[k]) || 0), 0));
  };
  const wraps = (text, st, w, own = true) => {
    if (w === null || st.textWrapMode === 'nowrap'
        || /^(nowrap|pre)$/.test(st.whiteSpace)) return false;
    const breaks = BREAKS.test(text) || /^break-(all|word)$/.test(st.wordBreak)
      || (st.overflowWrap || 'normal') !== 'normal' || st.lineBreak === 'anywhere';
    if (!breaks) return false;
    const ti = String(st.textIndent || '0px').replace(/\s+each-line\s*$/, '');
    const indent = own ? cssLength(ti, w) : 0;
    if (indent === null) throw new Unreadable('text-indent past reading');
    return measured(text, st) + Math.max(0, indent) > w + 0.5;
  };
  const oneLine = (text, st, w, own = true) => {
    if (wraps(text, st, w, own)) throw new Unreadable('generated text on two lines');
  };
  const px = (st, k) => parseFloat(st[k]) || 0;
  const sides = (st, side) => ['margin', 'border', 'padding'].reduce((n, b) =>
    n + px(st, b === 'border' ? `border${side}Width` : `${b}${side}`), 0);
  // A floated generated box (w) of n with some size.
  const floatedPseudo = (n, w) => {
    const st = getComputedStyle(n, w);
    if (st.display === 'none' || /^(none|normal)$/.test(st.content)
        || st.float === 'none') return false;
    const t = pseudoText(n, w, '').trim();
    return !!t || textWidth(t, st) + sides(st, 'Left') + sides(st, 'Right') > 0
      || parseFloat(st.width) > 0 || parseFloat(st.height) > 0;
  };
  // Halt (Unreadable) when a floated box of some size can push the line of
  // el's ::before or ::after text (which) aside, as far down as it reaches,
  // whatever either box's display: the other generated box, or an element
  // anywhere inside el, or a generated box of one, however deep (in a
  // display: contents wrapper too). An empty 140px ::before floated left
  // puts a block ::after's "From" 140px further in, past knowing here. A
  // box that sets up its own formatting context (ownContext) keeps every
  // float inside it, its own generated boxes' too: an icon floated in an
  // absolute wrapper moves no text outside it; floated itself, it does.
  const floatsBeside = (el, which) => {
    for (const w of ['::before', '::after']) {
      if (w !== which && floatedPseudo(el, w)) {
        throw new Unreadable('floated generated box beside the text');
      }
    }
    const inside = [...flatKids(el)];
    while (inside.length) {
      const c = inside.shift();
      if (c.nodeType !== 1) continue;
      const cs = getComputedStyle(c);
      if (cs.display === 'none') continue;
      if (cs.float !== 'none') {
        const r = c.getBoundingClientRect();
        if (r.width > 0 || r.height > 0
            || sides(cs, 'Left') + sides(cs, 'Right') > 0) {
          throw new Unreadable('floated box beside the generated text');
        }
      }
      if (ownContext(cs, c)) continue;
      if (floatedPseudo(c, '::before') || floatedPseudo(c, '::after')) {
        throw new Unreadable('floated generated box beside the generated text');
      }
      inside.push(...flatKids(c));
    }
  };
  // Where an element's ::before or ::after text (which) is drawn, as a
  // piece: no Range places it, but pseudoText() reads only such text laid
  // out in flow, just before the element's first child in flow (::before)
  // or after its last (::after), where that child is laid out: a span set
  // 68px left of its place (position: relative) is drawn there, but leaves
  // the generated text where layout put it, its own box (margin, border,
  // padding, text) between them: a "From" with a 24px right margin ends
  // 24px left of where the span is laid out, so a span drawn 8px left of
  // its place still reads after it. With no such child, or one
  // moved past knowing, at the start (::before) or end (::after) of the
  // element's own content box; on its box with none. Its indent is read
  // first, wherever it is set: one past reading (placed) places it nowhere,
  // at the right edge too, where its x is not moved by it. A float that
  // can push its line aside (floatsBeside) halts before any of it: a 1px
  // block in flow beside a nested float never places the text after it.
  const pseudoPiece = (el, which) => {
    if (!shown(el)) return null;
    const text = pseudoText(el, which, '').split(/\s+/).filter(Boolean).join(' ');
    if (!text) return null;
    const before = which === '::before';
    const left = before !== (getComputedStyle(el).direction === 'rtl');
    const ps = getComputedStyle(el, which), pp = k => parseFloat(ps[k]) || 0;
    const indent = placed(text, ps);
    oneLine(text, ps, boxWidth(ps));
    floatsBeside(el, which);
    const range = document.createRange();
    const kids = flatKids(el);
    for (const c of before ? kids : kids.reverse()) {
      let rs;
      if (c.nodeType === 3) {
        if (!shownText(c).trim()) continue;
        range.selectNodeContents(c);
        rs = [...range.getClientRects()];
      } else if (c.nodeType === 1) {
        const s = getComputedStyle(c);
        if (s.display === 'none' || /^(absolute|fixed)$/.test(s.position)
            || s.float !== 'none') continue;
        rs = [...c.getClientRects()];
      } else {
        continue;
      }
      rs = rs.filter(q => q.width > 0 && q.height > 0);
      if (!rs.length) continue;
      const shift = displaced(c);
      if (!shift) break;
      const q = before ? rs[0] : rs[rs.length - 1];
      const cm = k => c.nodeType === 1 ? parseFloat(getComputedStyle(c)[k]) || 0 : 0;
      // Set left of the child: its text ends at the child's margin edge,
      // less its own right margin, border and padding; set right, it
      // starts past the child's margin edge and its own left ones.
      const x = left
        ? q.left - cm('marginLeft') - pp('marginRight') - pp('borderRightWidth')
          - pp('paddingRight') - textWidth(text, ps) - 0.01
        : q.right + cm('marginRight') + pp('marginLeft') + pp('borderLeftWidth')
          + pp('paddingLeft') + 0.01;
      return [text, x + indent - shift[0], q.top - shift[1], q.height];
    }
    const own = [...el.getClientRects()].filter(q => q.width > 0 && q.height > 0);
    if (!own.length) {
      const [l, t, , h] = box(el);
      return [text, l, t, h];
    }
    const q = before ? own[0] : own[own.length - 1];
    const s = getComputedStyle(el), px = k => parseFloat(s[k]) || 0;
    const top = q.top + px('borderTopWidth') + px('paddingTop');
    const bottom = q.bottom - px('borderBottomWidth') - px('paddingBottom');
    const h = Math.max(0, Math.min(bottom - top,
      parseFloat(s.lineHeight) || px('fontSize') * 1.2));
    return [text, alonePlace(el, which, q, s, text, ps), before ? top : bottom - h, h];
  };
  // Where the text of an element's ::before or ::after (which, its style
  // ps) with no child in flow beside it starts, its element's box q of
  // style s: the two generated boxes are the one line of its content box,
  // ::before first, set by the element's own text-indent, alignment and
  // direction (as inset sets text), each box's text past its own margin,
  // border and padding and, an inline-block, where its own text-indent and
  // alignment put it in it; a block one is a line of its own. A "From"
  // ::after indented 20px in a left-aligned button starts 20px in, never
  // at its right edge. A generated box with no text (content "") is on
  // that line too, as wide as its width, margin, border and padding make
  // it: an empty 140px ::before puts an ::after's "From" 140px further in.
  // Set apart (absolute, fixed, floated), two that do not fit on one line,
  // text that wraps in its own box or line (wraps), an empty box of some
  // size on a line of its own, or the other box, or any element inside the
  // element or a ::before or ::after of one, however deep (in a display:
  // contents wrapper too), floated with some size (it pushes the line
  // aside, block or inline), it is past knowing: Unreadable (floatsBeside,
  // asked before any placement).
  const alonePlace = (el, which, q, s, text, ps) => {
    const px = (st, k) => parseFloat(st[k]) || 0;
    const cl = q.left + px(s, 'borderLeftWidth') + px(s, 'paddingLeft');
    const cw = Math.max(0, q.right - px(s, 'borderRightWidth') - px(s, 'paddingRight')
      - cl);
    const apart = st => /^(absolute|fixed)$/.test(st.position) || st.float !== 'none';
    if (apart(ps)) throw new Unreadable('generated text set apart');
    const inner = (t, st, w) => st.display === 'inline' ? 0 : placed(t, st, w);
    if (!/^inline/.test(ps.display)) {
      const w = Math.min(Math.max(0, cw - sides(ps, 'Left') - sides(ps, 'Right')),
        boxWidth(ps) ?? Infinity);
      oneLine(text, ps, w);
      return cl + sides(ps, 'Left') + inner(text, ps, w);
    }
    const line = [];
    for (const w of ['::before', '::after']) {
      const st = w === which ? ps : getComputedStyle(el, w);
      const t = w === which ? text
        : pseudoText(el, w, '').split(/\s+/).filter(Boolean).join(' ');
      if (st.display === 'none' || /^(none|normal)$/.test(st.content)) continue;
      const width = textWidth(t, st) + sides(st, 'Left') + sides(st, 'Right');
      // A floated one of some size halted above; one of none takes no room.
      if (apart(st)) continue;
      if (!t) {
        // An empty box takes its room on the line, or, one of its own,
        // sets the line past knowing.
        const tall = parseFloat(st.height) > 0;
        if (!/^inline/.test(st.display) && (width !== 0 || tall)) {
          throw new Unreadable('generated box on a line of its own');
        }
        if (!/^inline/.test(st.display) || width === 0) continue;
      } else if (!/^inline/.test(st.display)) {
        throw new Unreadable('generated text on two lines');
      }
      line.push([w, t, st, width]);
    }
    const rtl = s.direction === 'rtl';
    const ti = String(s.textIndent || '0px').replace(/\s+each-line\s*$/, '');
    const indent = cssLength(ti, cw);
    if (indent === null) throw new Unreadable('text-indent past reading');
    const total = line.reduce((n, l) => n + l[3], 0);
    if (line.length > 1 && total > cw - indent + 0.5) {
      throw new Unreadable('generated text on two lines');
    }
    // An inline one alone wraps in the element's line as its own text does.
    for (const [, t, st] of line) {
      if (t && st.display === 'inline') oneLine(t, st, Math.max(0, cw - indent), false);
    }
    const last = s.textAlignLast.replace(/^-webkit-/, '');
    let align = last !== 'auto' ? last : s.textAlign.replace(/^-webkit-/, '');
    if (align === 'justify' || align === 'match-parent') align = 'start';
    const share = align === 'center' ? 0.5
      : align === 'end' || align === (rtl ? 'left' : 'right') ? 1 : 0;
    const lead = indent + share * Math.max(0, cw - indent - total);
    let at = rtl ? cl + cw - lead : cl + lead;
    for (const [w, t, st, width] of line) {
      const start = rtl ? at - width : at;
      if (w === which) return start + sides(st, 'Left') + inner(t, st, null);
      at = rtl ? at - width : at + width;
    }
    throw new Unreadable('generated text not laid out');
  };
  const pieces = el => {
    const out = [];
    const generated = (node, which) => {
      const p = pseudoPiece(node, which);
      if (p) out.push(p);
    };
    const walk = node => {
      for (const c of flatKids(node)) {
        if (c.nodeType === 1) {
          if (getComputedStyle(c).display !== 'none') {
            generated(c, '::before');
            walk(c);
            generated(c, '::after');
          }
        } else if (c.nodeType === 3) {
          const text = shownText(c).split(/\s+/).filter(Boolean).join(' ');
          if (!text) continue;
          const range = document.createRange();
          range.selectNodeContents(c);
          const q = [...range.getClientRects()].find(r => r.width > 0 && r.height > 0);
          if (q) out.push([text, q.left, q.top, q.height]);
        }
      }
    };
    generated(el, '::before');
    walk(el);
    generated(el, '::after');
    return out;
  };
  // Down the screen, then across, as _reading_order reads a dialog's
  // nodes: a piece is on a line when its middle is within half a line's
  // height of the line's first.
  const drawn = ps => {
    const lines = [];
    for (const p of [...ps].sort((a, b) => (a[2] + a[3] / 2) - (b[2] + b[3] / 2))) {
      const line = lines[lines.length - 1], f = line && line[0];
      if (f && Math.abs(p[2] + p[3] / 2 - (f[2] + f[3] / 2)) < Math.max(f[3], p[3]) / 2) {
        line.push(p);
      } else {
        lines.push([p]);
      }
    }
    return lines.flatMap(line => line.sort((a, b) => a[1] - b[1]));
  };
  const bare = t => t.replace(/\s+/g, '');
  // The text el renders as drawn, with its pieces in that order: an option
  // whose flex row-reverse draws "From To" as "To From" reads "To From",
  // here and wherever it is matched or pressed.
  const look = el => {
    let text = renderedText(el);
    const ps = pieces(el), order = drawn(ps);
    if (order.some((p, i) => p !== ps[i])) {
      if (bare(text) !== bare(ps.map(p => p[0]).join(''))) {
        throw new Unreadable('reordered text beside generated text');
      }
      text = order.map(p => p[0]).join(' ');
    }
    return [text, order];
  };
  const read = el => {
    if (!shown(el)) return null;
    const [text, order] = look(el);
    const option = options.some(o => o === el || o.contains(el));
    const at = box(el);
    return [text, ...at, option,
      order.map(([t, x, y]) => [t, Math.round(x - origin.left),
        Math.round(y - origin.top)]),
      [Math.round(at[0] - origin.left), Math.round(at[1] - origin.top)]];
  };
  try {
    return [nodes.map(read), options.map(el => shown(el) ? look(el)[0] : null)];
  } catch (e) {
    if (e instanceof Unreadable) return 'openadapt:unreadable';
    throw e;
  }
}
"""
)

#: What a look (:data:`_SHOWN_JS`) returns when the page changed while
#: Playwright found the elements it reads.
_MOVED = "openadapt:moved"

#: What a list row is (:data:`_ROWS_JS`), for a look at the list and for
#: the last look before a row is pressed (:data:`_LAST_LOOK_JS`), in the
#: one task each reads it in: ``identity(row)``, each element of it and its
#: attributes, the forms it names by their place in ``forms`` (read once
#: each), and the Files it holds (``pending``); ``heard`` as
#: :data:`_ROWS_JS` takes it.
_ROW_IDENTITY_JS = (
    """
  const OPAQUE = '"""
    + _OPAQUE
    + """';
  const KEEP = /^(id|name|href|xlink:href|action|formaction|formmethod|formtarget|formenctype|formnovalidate|form|src|value|title|for|aria-label|data-.*)$/;
  const LINK = /^(href|xlink:href|action|formaction|src)$/;
  const leads = (n, v) => {
    try {
      return new URL(v, n.ownerDocument.baseURI).href;
    } catch (e) {
      return null;
    }
  };
  // The form's own attributes, read past any control named "action" or
  // "getAttribute" in it, which a form's properties give in their place.
  const attr = Element.prototype.getAttribute;
  const FORM_OF = ['HTMLButtonElement', 'HTMLInputElement', 'HTMLSelectElement',
    'HTMLTextAreaElement', 'HTMLFieldSetElement', 'HTMLObjectElement',
    'HTMLOutputElement', 'HTMLLabelElement', 'HTMLLegendElement', 'HTMLOptionElement']
    .map(c => window[c] && Object.getOwnPropertyDescriptor(window[c].prototype, 'form'))
    .filter(d => d && d.get);
  const formOf = n => {
    for (const d of FORM_OF) {
      try {
        const f = d.get.call(n);
        return f instanceof HTMLFormElement ? f : null;
      } catch (e) {
        // Not this kind of element.
      }
    }
    return null;
  };
  // The form's controls, read past any control named "elements".
  const ELEMENTS = Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, 'elements').get;
  const SUBMITS = /^(submit|image)$/;
  // A file as the form sends it: its name, size, type and time, and what
  // it holds (its bytes' SHA-256, or the bytes themselves where the page
  // offers no digest), put in its key once the look is taken (readFiles),
  // in a look at the list and in the last look before a press alike: a
  // File never changes, and one put in its place, its name, size, type
  // and time alike, is another File, read as it is: every File, unnamed
  // and empty too (new File([], "") set through ElementInternals). Only
  // the empty one a payload holds for a file input with no file chosen,
  // which Chromium makes afresh, of a new time, at every build, is read by
  // its name and type alone (build).
  // Each File taken, and its key.
  const pending = [];
  const fileKey = v => {
    const key = [v.name, v.size, v.type, v.lastModified];
    pending.push([v, key]);
    return key;
  };
  const hex = b => Array.from(new Uint8Array(b), x => x.toString(16).padStart(2, '0')).join('');
  const contents = async v => {
    let buf;
    try {
      buf = await v.arrayBuffer();
    } catch (e) {
      throw new Unreadable('file');
    }
    if (globalThis.crypto && crypto.subtle) {
      return 'sha256:' + hex(await crypto.subtle.digest('SHA-256', buf));
    }
    if (buf.byteLength > 1048576) throw new Unreadable('file past reading here');
    return 'bytes:' + hex(buf);
  };
  const readFiles = async () => {
    const held = new Map();
    for (const [v, key] of pending) {
      if (!held.has(v)) held.set(v, contents(v));
      key.push(await held.get(v));
    }
  };
  // Each control as it takes part in what the form submits: its name,
  // kind, value (a submit button's never: only the one pressed is sent,
  // and that one is the row, its value read there), checked, multiple,
  // dirname, disabled (by a disabled fieldset too) and barred under a
  // datalist, each option's value, selected and disabled (by a disabled
  // optgroup too), a dirname control's direction (computed, and as HTML
  // reads it) and a file input's files (fileKey): a selected option
  // disabled on hover is no longer sent. From these alone the browser
  // builds what a form of native controls sends.
  const direction = c => {
    let rtl = null;
    try {
      rtl = c.matches(':dir(rtl)');
    } catch (e) {
      // No :dir() in this browser: the computed direction stands.
    }
    return [getComputedStyle(c).direction, rtl];
  };
  // A textarea's wrapping as it sends its value: its wrap, columns and
  // rows, and where it wraps hard (Chromium breaks the value sent where
  // its lines break), what lays its lines out: its box on both axes (set
  // vertically, its lines run down it: a top padding turned 50px on hover
  // shortens every line), font, line height, spacing, white-space and
  // breaking rules, indent, direction and writing mode, and whether it
  // renders at all. "soft" turned "hard" on hover, its columns or its
  // letter-spacing changed, sends another value under the same .value.
  // Chromium wraps hard for "physical" and "on" too, in any case.
  const LINES = ['display', 'font', 'lineHeight', 'letterSpacing', 'wordSpacing',
    'whiteSpace', 'wordBreak', 'overflowWrap', 'lineBreak', 'hyphens', 'textIndent',
    'tabSize', 'direction', 'writingMode', 'textOrientation', 'textTransform',
    'fontFeatureSettings', 'fontVariationSettings', 'fontKerning', 'textRendering',
    'boxSizing', 'paddingTop', 'paddingRight', 'paddingBottom', 'paddingLeft',
    'borderTopWidth', 'borderRightWidth', 'borderBottomWidth', 'borderLeftWidth',
    'width', 'height'];
  // Its glyphs too: the fonts the page holds and whether each is loaded
  // (a face loaded before and added on hover sets the same computed font
  // in narrower glyphs), and the value's width measured in its font.
  const HARD = /^(hard|physical|on)$/i;
  let canvas = null;
  const glyphs = (c, st) => {
    const faces = document.fonts ? [...document.fonts].map(f => [f.family, f.weight,
      f.style, f.stretch, f.unicodeRange, f.status]) : null;
    canvas = canvas || document.createElement('canvas').getContext('2d');
    canvas.font = [st.fontStyle, st.fontVariant, st.fontWeight,
      st.fontSize + '/' + st.lineHeight, st.fontFamily].join(' ');
    return [faces, canvas.font, canvas.measureText(c.value).width];
  };
  const wrapping = c => {
    if (c.localName !== 'textarea') return null;
    const hard = HARD.test(String(c.wrap));
    const st = hard ? getComputedStyle(c) : null;
    return [c.wrap, c.cols, c.rows, c.readOnly, hard ? [c.clientWidth, c.clientHeight,
      c.scrollWidth, c.scrollHeight, !!c.checkVisibility && c.checkVisibility(),
      ...LINES.map(k => st[k]), glyphs(c, st)] : null];
  };
  const controls = els => els.map(c => {
    const type = typeof c.type === 'string' ? c.type : '';
    const submits = (c.localName === 'button' && type === 'submit')
      || (c.localName === 'input' && SUBMITS.test(type));
    const files = c.localName === 'input' && type === 'file'
      ? (c.files && c.files.length ? [...c.files].map(fileKey) : 'none') : null;
    return [c.localName, attr.call(c, 'name'), type,
      submits ? null : typeof c.value === 'string' ? c.value : null,
      c.checked === true, c.multiple === true, attr.call(c, 'dirname'),
      c.matches(':disabled'), !!c.closest('datalist'),
      c.localName === 'select' ? [...c.options].map(o => [o.value, o.selected,
        o.disabled, o.matches(':disabled')]) : null,
      attr.call(c, 'dirname') === null ? null : direction(c), files, wrapping(c)];
  });
  // Whether page code hears the form's payload being built (a formdata
  // listener on the window, the form, or a node its event passes on the
  // way up, through slots in closed shadow roots too), asked of DevTools'
  // own getEventListeners in this very task, right before any payload is
  // built (_FORMDATA_HEARS_JS, set up by _mark_formdata_heard): a listener
  // added at any moment before is heard. It may change what is sent at
  // the press in any way, past reading here. Asked of a look only once it
  // reads a submit row or a form-associated element in a form (heard
  // null: asked back, ASK); where the browser has no DevTools (heard
  // false), or the check is not there, every form is heard.
  const ASK = {};
  const HEARS = heard === true ? document[Symbol.for("""
    + json.dumps(_FORMDATA_HEARD_KEY)
    + """)] : null;
  const heardBy = f => {
    if (heard === null || heard === undefined) throw ASK;
    return typeof HEARS !== 'function' || HEARS(f) !== false;
  };
  // What the form submits past its native controls: a form-associated
  // element's value (ElementInternals.setFormValue(), which no .value
  // shows), read off the payload the browser builds (FormData, every
  // entry of it) only where no page code hears it built; heard, past
  // reading (opaque). A form of native controls alone is read by its
  // controls: no payload is built for a look, no page listener run.
  // With LATER (a look at the whole list, _ROWS_JS) no payload is built
  // here at all: the form is left for _FORM_PAYLOADS_JS, which builds it
  // in a task of its own right after DevTools has sent every shadow root
  // pushed (a closed root attached since the listeners were read, its
  // slot hearing formdata, is found before any payload is built), and is
  // read as PAYLOAD_LATER and its place. A look read again after the
  // Files were read (_LAST_LOOK_JS) builds it again, each File in it the
  // very File taken.
  // Built, its formdata event is stopped where its dispatch starts (the
  // window; for a form in a shadow root, which formdata, never composed,
  // does not leave, that root; the root of a form off the page), above
  // every node it could reach: the entries are all made before it is sent, and no page
  // listener runs, not even one in a closed root attached since the
  // listeners were read (the shadow roots DevTools pushed then halt
  // after the build).
  const NATIVE = new Set(['button', 'fieldset', 'input', 'object', 'output', 'select',
    'textarea']);
  const later = [];
  const listen = EventTarget.prototype.addEventListener;
  const unlisten = EventTarget.prototype.removeEventListener;
  const stopFormdata = ev => ev.stopImmediatePropagation();
  const build = f => {
    if (heardBy(f)) return OPAQUE;
    const top = Node.prototype.getRootNode.call(f);
    const starts = top === f.ownerDocument ? [window, top] : [top];
    // Built twice: a File the form holds (in a file input, or set through
    // ElementInternals) is the same File in both; the empty one made for
    // a file input with no file chosen is made afresh in each, and is the
    // only File read by its name and type alone. Any other File made
    // afresh is past reading.
    let fd, again;
    try {
      for (const t of starts) listen.call(t, 'formdata', stopFormdata, true);
      fd = new FormData(f);
      again = new FormData(f);
    } catch (e) {
      throw new Unreadable('form payload');
    } finally {
      for (const t of starts) unlisten.call(t, 'formdata', stopFormdata, true);
    }
    const held = new Set([...again].map(([, v]) => v));
    return [...fd].map(([k, v]) => {
      if (typeof v === 'string') return [k, v];
      if (held.has(v)) return [k, fileKey(v)];
      if (v.name === '' && v.size === 0) return [k, ['', 0, v.type]];
      throw new Unreadable('file made afresh');
    });
  };
  const payload = (f, els) => {
    if (els.every(c => NATIVE.has(c.localName))) return null;
    if (heardBy(f)) return OPAQUE;
    if (LATER) {
      later.push(f);
      return '"""
    + _PAYLOAD_LATER
    + """' + (later.length - 1);
    }
    return build(f);
  };
  // Each form a row's elements belong to read once in this look, each
  // element naming it by its place in forms: rows sharing one form never
  // each carry all of it. Its document's encoding too, which a hidden
  // "_charset_" control sends.
  const forms = [], formAt = new Map();
  const sends = f => {
    if (!formAt.has(f)) {
      const action = attr.call(f, 'action');
      const els = [...ELEMENTS.call(f)];
      formAt.set(f, forms.length);
      forms.push([action ? leads(f, action) : f.ownerDocument.URL,
        ...['method', 'target', 'enctype', 'accept-charset', 'novalidate', 'id', 'name']
          .map(a => attr.call(f, a)), controls(els), payload(f, els),
        f.ownerDocument.characterSet]);
    }
    return formAt.get(f);
  };
  // What a submit row adds to its form's payload when it is the one
  // pressed: its name and value (an image's name alone: where it is
  // pressed sets its x and y), its dirname and direction; the rest is the
  // form's own (sends). One whose form page code hears built (heardBy)
  // sends whatever that code makes of it: past reading (opaque), never
  // pressed.
  const isSubmit = n => {
    const type = typeof n.type === 'string' ? n.type : '';
    return (n.localName === 'button' && type === 'submit')
      || (n.localName === 'input' && SUBMITS.test(type));
  };
  const share = (f, n) => {
    if (heardBy(f)) return OPAQUE;
    const image = n.localName === 'input' && n.type === 'image';
    return [attr.call(n, 'name'), image || typeof n.value !== 'string' ? null : n.value,
      attr.call(n, 'dirname'), attr.call(n, 'dirname') === null ? null : direction(n), image];
  };
  const identity = row => {
    const said = [];
    const nodes = [row, ...everything(row, [])];
    if (row.shadowRoot) everything(row.shadowRoot, nodes);
    for (const n of nodes) {
      const attrs = [];
      for (const a of n.attributes) {
        if (KEEP.test(a.name)) attrs.push([a.name, a.value]);
        if (LINK.test(a.name)) attrs.push(['.' + a.name, leads(n, a.value)]);
      }
      if (typeof n.value === 'string') attrs.push(['.value', n.value]);
      const form = formOf(n);
      if (form) attrs.push(['.form', sends(form)]);
      if (form && isSubmit(n)) attrs.push(['.sent', share(form, n)]);
      said.push([n.localName, attrs]);
    }
    return said;
  };
"""
)

#: The list's rows at one instant, as ``[rows, elements]`` (``elements``
#: only with ``keep``, else null: a count or digest leaves no handle in the
#: browser): the item
#: selector ``sel`` matched here (:data:`_LOOK_JS`), and for each element
#: it matches ``[text, identity]`` when it is shown (its own box, or, for a
#: row with none or one clipped away, a descendant that shows), else null:
#: the text it renders and the attributes that tell rows alike in text
#: apart (a link's ``href``, ``id``, ``data-*``, a label, a value) of it
#: and each element in it, in its open shadow roots too, in document order,
#: with where each ``href``, ``action``, ``formaction`` or ``src`` leads
#: from the document's base as it is now: a relative ``href="1"`` that
#: leads elsewhere once the page's ``<base>`` changes is another row. An
#: element with a form (``.form``: an ancestor ``<form>`` or one named by
#: ``form="id"``, outside the row or not) names that form by its place in
#: the look's forms (the third item returned), each form read there once
#: however many rows share it: where it sends them (its action resolved,
#: its method, target, enctype and accept-charset) beside the element's
#: own ``formaction``/``formmethod``/``formtarget``/``formenctype``: a
#: submit row whose form's action turns ``/second`` on hover is another
#: row. So does every control that form submits (``form.elements``, in
#: order, inside the row or not: its name, kind, value, checked, multiple,
#: dirname and its direction, disabled (a fieldset's too), whether a
#: datalist bars it, and each option's value, selected and disabled (an
#: optgroup's too, a file input's files by what each holds); a submit
#: button's value only on the row itself, the one pressed, its name,
#: value and dirname there), and its document's encoding: from these the
#: browser builds what a form of native controls sends, so no payload is
#: built for a look, which would run the page's ``formdata`` listeners.
#: A form holding a form-associated element is read by its whole payload
#: too (``new FormData(form)``: ``setFormValue()`` shows in no
#: ``.value``), only where no page code listens for it being built
#: (``heard``, :meth:`PlaywrightAnchorKernel._mark_formdata_heard`).
#: Where page code does, what is sent is whatever it makes of it at the
#: press: that form's payload, and a submit row's share, read
#: :data:`_OPAQUE`, and the row is never pressed. A look that reads a
#: submit row or a form-associated element in a form with ``heard`` null
#: returns :data:`_ASK_HEARD` to be asked again once the listener check
#: is set up. A hidden ``item_id`` turned ``B``, the selected option
#: disabled, a file put in another's place or a value set through
#: ElementInternals, on hover, is another row.
#: Which elements match, which show, their order and what each is all come
#: from this one task, a selector only Playwright parses matched there too
#: (:data:`_PW_QUERY_JS`). One no task can match, or a list of selectors
#: matching in two trees (whose order may not be Playwright's), is
#: :data:`_NOT_CSS`: never found by a Playwright query apart from the read.
#: :data:`_UNREADABLE` when a row cannot be read.
_ROWS_JS = (
    "async ([sel, keep, heard]) => {"
    + _LOOK_JS
    + "\n  const LATER = true;"
    + _ROW_IDENTITY_JS
    + """
  try {
    let els;
    try {
      els = matching(sel);
    } catch (e) {
      if (e instanceof Unreadable) throw e;
      return ['openadapt:not-css', []];
    }
    if (listed(sel) && new Set(els.map(e => e.getRootNode())).size > 1) {
      return ['openadapt:not-css', []];
    }
    const rows = els.map(el => (shown(el) ? [renderedText(el), identity(el)] : null));
    // The forms whose payload is built apart (_FORM_PAYLOADS_JS), left
    // where it finds them; none built here.
    document[Symbol.for('"""
    + _PAYLOAD_FORMS_KEY
    + """')] = later;
    // Every file the look took, read now into its key: the Files
    // themselves were taken in the one task above, and none changes.
    await readFiles();
    return [rows, keep ? els : null, forms];
  } catch (e) {
    if (e instanceof Unreadable) return ['openadapt:unreadable', []];
    if (e === ASK) return ['"""
    + _ASK_HEARD
    + """', []];
    throw e;
  }
}"""
)

#: The payload of each form :data:`_ROWS_JS` left on the document
#: (:data:`_PAYLOAD_FORMS_KEY`, a form holding a form-associated element),
#: in order, as :data:`_ROW_IDENTITY_JS` reads one (its entries, each File
#: by what it holds; :data:`_OPAQUE` where page code hears it built),
#: built in this one task, run through DevTools right after it has sent
#: every shadow root pushed
#: (:meth:`PlaywrightAnchorKernel._form_payloads`); :data:`_UNREADABLE`
#: for one that cannot be read.
_FORM_PAYLOADS_JS = (
    "(async () => {\n  class Unreadable extends Error {}\n"
    "  const heard = true, LATER = false;"
    + _ROW_IDENTITY_JS
    + """
  const left = document[Symbol.for('"""
    + _PAYLOAD_FORMS_KEY
    + """')];
  document[Symbol.for('"""
    + _PAYLOAD_FORMS_KEY
    + """')] = null;
  try {
    if (!Array.isArray(left)) throw new Unreadable('forms');
    const got = left.map(f => {
      if (!(f instanceof HTMLFormElement)) throw new Unreadable('form');
      return build(f);
    });
    await readFiles();
    return got;
  } catch (e) {
    return 'openadapt:unreadable';
  }
})()"""
)

#: The rendered text of the first shown match of each of ``sels`` ('' for
#: none), or of every shown match where ``every`` says so (a detail's
#: identity header, read beside its fields), all matched and read in this
#: one task (:data:`_LOOK_JS`, a selector only Playwright parses by
#: :data:`_PW_QUERY_JS`): a detail's title and status, and the record it is
#: shown for, are never read off two renders. :data:`_NOT_CSS` when one
#: selector cannot be matched in this task: no Playwright query apart from
#: it is ever taken in its place. :data:`_UNREADABLE` for text that cannot
#: be read.
_FIELDS_JS = (
    "([sels, every]) => {"
    + _LOOK_JS
    + """
  try {
    let shownEls;
    try {
      shownEls = sels.map(a => shownMatching(a));
    } catch (e) {
      if (e instanceof Unreadable) throw e;
      return 'openadapt:not-css';
    }
    return shownEls.map((els, i) => (every[i] ? els.map(el => renderedText(el))
      : els[0] ? renderedText(els[0]) : ''));
  } catch (e) {
    if (e instanceof Unreadable) return 'openadapt:unreadable';
    throw e;
  }
}"""
)

#: Points tried on a box, as fractions of its width and height: its middle
#: first, then across it, a quarter, half and three quarters of the way down.
_FAN_JS = """
  const FAN = [[0.5, 0.5]];
  for (const fy of [0.25, 0.5, 0.75]) {
    for (const fx of [0.1, 0.3, 0.5, 0.7, 0.9]) FAN.push([fx, fy]);
  }
"""

#: Where to click one list row (:data:`_LOOK_JS`), as ``[element, x, y,
#: hit, chain]``: a point on the row, or, when its own box does not show
#: (no height), on what of it shows: a descendant's box or its own text
#: (``clickTarget``), past the first ``skip`` such points, with the element
#: hit there and the elements from it up to the row, all in this one task.
#: All five null for none, or where what shows cannot be told (a ``url()``
#: filter).
_CLICK_TARGET_JS = (
    "(el, skip) => {"
    + _LOOK_JS
    + _FAN_JS
    + """
  try {
    return clickTarget(el, skip) || [null, null, null, null, null];
  } catch (e) {
    if (e instanceof Unreadable) return [null, null, null, null, null];
    throw e;
  }
}"""
)

#: The item's page digest material, in one task: the rendered text of its
#: first shown match outside the copy controls, every copy control's labels
#: whether shown or not (its text, an input's value, its aria-label), and
#: which of them show, each with the text it renders. A copy control shown
#: only on hover changes only the last, while one whose label changes
#: ("Copy note 1" to "Copy note 2", in its markup or only in which of its
#: labels renders), or another taking its place, changes the rest or the
#: text it shows. Then the rendered text of the first shown match of each
#: of ``anchors`` (the item's fields and body, '' for none), outside the
#: copy controls: a status set apart from the item ("In Error" to "Final"
#: beside the same body) is another page. ``null`` for a selector
#: :data:`_LOOK_JS` cannot match or order; :data:`_UNREADABLE` for text it
#: cannot read.
_PAGE_JS = (
    "([item, copy, anchors]) => {"
    + _LOOK_JS
    + """
  try {
    const host = shownMatching(item)[0] || null;
    const copies = copy ? matching(copy) : [];
    const text = host ? renderedText(host, new Set(copies)) : '';
    const texts = anchors.map(a => {
      const el = shownMatching(a)[0];
      return el ? renderedText(el, new Set(copies)) : '';
    });
    const labels = copies.map(el => [
      (el.textContent || '').split(/\\s+/).join(' ').trim(),
      el.localName === 'input' ? el.value : '',
      el.getAttribute('aria-label') || '',
    ]);
    const showing = copies.map((el, i) => shown(el)
      ? [i, renderedText(el).split(/\\s+/).join(' ').trim()] : null).filter(Boolean);
    return [text, labels, showing, texts];
  } catch (e) {
    return e instanceof Unreadable ? 'openadapt:unreadable' : null;
  }
}
"""
)

#: In one task: the rendered text of every shown match of the identity
#: anchor, that of the first shown match of each field anchor ('' for none),
#: the body's rendered text (text at opacity 0 is no part of it, so a copy
#: holding it does not match), and the rendered text of the item anchor
#: outside its copy control, so an "Item 1 of 2" label in a shadow root, a
#: read-only field or ``::before`` content counts. Every
#: selector is matched in the same task (:data:`_LOOK_JS`); one it cannot
#: match or order as Playwright does, or text it cannot read, returns
#: ``null``: elements found by Playwright in another call could be another
#: item's by now.
_SNAPSHOT_JS = (
    "([identity, anchors, body, item, copy]) => {"
    + _LOOK_JS
    + """
  try {
    const ids = matching(identity).filter(shown).map(el => renderedText(el));
    const texts = anchors.map(a => {
      const el = shownMatching(a)[0];
      return el ? renderedText(el) : '';
    });
    const b = shownMatching(body)[0];
    const host = shownMatching(item)[0] || null;
    const skip = new Set(host ? matching(copy) : []);
    return [ids, texts, b ? renderedText(b) : '', host ? renderedText(host, skip) : ''];
  } catch (e) {
    return null;
  }
}
"""
)


#: The element hit at a point, through open shadow roots, and whether a
#: node is an element or inside it, up the tree it renders in (through the
#: slot a node renders in, and across shadow hosts). ``chainOf`` is every
#: element from one up that tree to ``top``, null when ``top`` is not
#: reached. ``toTop`` is where a point in this document is on the page, as
#: ``[x, y, offsets]``: through each same-origin frame around it, moved by
#: the frame's box, its border and padding (each frame's own move, nearest
#: first, in ``offsets``), each frame hit there in the document around it;
#: null when one is not hit there (covered, clipped away), scaled, from
#: another origin, or it or a box around it up to its document's root is
#: transformed (set on a motion path too), filtered, at opacity 0, inert or
#: (the frame) not visible or not rendered. ``labelledElsewhere`` is whether
#: a node is in a form control's label, up to its document's root, whose
#: control is not ``el`` itself (a checkbox inside a row ``el`` is another
#: control): pressing the label presses that control.
_HIT_JS = (
    _UP_JS
    + _FAN_JS
    + _ROLE_JS
    + """
  const flatUp = e => domFlatUp(e);
  const hitIn = (doc, x, y) => {
    let hit = doc.elementFromPoint(x, y);
    while (hit && hit.shadowRoot) {
      const inner = hit.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === hit) break;
      hit = inner;
    }
    return hit;
  };
  const hitAt = (x, y) => hitIn(document, x, y);
  const inside = (n, el) => {
    for (let e = n; e; e = flatUp(e)) {
      if (e === el) return true;
    }
    return false;
  };
  const chainOf = (n, top) => {
    const out = [];
    for (let e = n; e; e = flatUp(e)) {
      out.push(e);
      if (e === top) return out;
    }
    return null;
  };
  // A press on interactive content in a label is that content's, not the
  // label's.
  const ACTIVE = 'a[href], button, input:not([type="hidden"]), select, textarea,'
    + ' details, iframe, embed, object, audio[controls], video[controls], img[usemap]';
  // A control of its own, by markup or role (roleControl; a gridcell of
  // row el is el's): pressed inside el, el is not what is pressed.
  const isControl = (e, el) => e.matches(ACTIVE) || roleControl(e, el);
  const labelledElsewhere = (n, el, controls = true) => {
    let below = true;
    for (let e = n; e; e = flatUp(e)) {
      if (e === el) below = false;
      if (e.localName === 'label') {
        const c = e.control;
        if (c && c !== el) return true;
      } else if (controls && below && isControl(e, el)) {
        return true;
      } else if (e.matches(ACTIVE)) {
        return false;
      }
    }
    return false;
  };
  // Whether frame f is shown as laid out, from it up to the root of the
  // document around it: none of those boxes transformed (a reflected frame
  // keeps its size; a motion path turns it), filtered (opacity(0) hides it
  // at opacity 1), at opacity 0 or inert, and f itself visible and rendered.
  // checkVisibility walks the boxes it renders in as layout does, through a
  // closed shadow root's too, where the slot it is in is out of reach.
  const framePlain = f => {
    const view = f.ownerDocument.defaultView;
    if (view.getComputedStyle(f).visibility !== 'visible') return false;
    if (f.checkVisibility && !f.checkVisibility({
      checkOpacity: true, checkVisibilityCSS: true, contentVisibilityAuto: true,
    })) return false;
    for (let e = f; e; e = flatUp(e)) {
      const s = view.getComputedStyle(e);
      if (e.hasAttribute('inert')) return false;
      if ([s.transform, s.translate, s.rotate, s.scale].some(v => v && v !== 'none')) {
        return false;
      }
      if ((s.offsetPath && s.offsetPath !== 'none') || (s.filter && s.filter !== 'none')) {
        return false;
      }
      if (s.display !== 'contents' && parseFloat(s.opacity) <= 0) return false;
    }
    return true;
  };
  const toTop = (x, y) => {
    let win = window;
    const offsets = [];
    while (win !== win.top) {
      let f = null;
      try {
        f = win.frameElement;
      } catch (e) {
        return null;
      }
      if (!f || !framePlain(f)) return null;
      const r = f.getBoundingClientRect(), s = f.ownerDocument.defaultView.getComputedStyle(f);
      if (Math.abs(r.width - f.offsetWidth) > 0.5
          || Math.abs(r.height - f.offsetHeight) > 0.5) return null;
      const ox = r.left + parseFloat(s.borderLeftWidth) + parseFloat(s.paddingLeft);
      const oy = r.top + parseFloat(s.borderTopWidth) + parseFloat(s.paddingTop);
      offsets.push([ox, oy]);
      x += ox;
      y += oy;
      if (hitIn(f.ownerDocument, x, y) !== f) return null;
      win = win.parent;
    }
    return [x, y, offsets];
  };
"""
)

#: Where to press an element, before the pointer comes, as ``[x, y, hit]``
#: in its own document (a frame's, in a frame): a point in one of its boxes
#: (a wrapped link has one per line), as far as the viewport and every box
#: around it that clips (an overflow other than visible, paint containment)
#: show it, its middle first, where the element hit is the element or
#: inside it; ``hit`` is that element, and ``chain`` the elements from it
#: up to the control, taken in the same task; never a point in a form
#: control's label whose control is another (``labelledElsewhere``: a row
#: in a checkbox's label toggles the box), nor, with ``controls``, on another
#: control inside it; ``skip`` such points are passed over first (one
#: DevTools found on a control in a closed shadow root). The body clips as
#: any box does,
#: unless its overflow is the viewport's (the root's is visible, and
#: neither has any containment); the root's overflow is always the
#: viewport's. A border is cut as the box is shown, scaled with it, on the
#: side it shows on (a reflected box shows its left border on its right);
#: a box turned or skewed, by its own transform or one around it, is cut at
#: its padding box as shown (its local corners inside the borders, taken
#: through its transforms), each point tried inside it. A box only the viewport cuts is tried after: a control set out
#: of a clip it is in shows past it. All four null for none.
_AIM_JS = (
    "(el, [skip, controls]) => {"
    + _HIT_JS
    + _BODY_CLIPS_JS
    + _QUAD_JS
    + """
  let [cl, ct, cr, cb] = [0, 0, innerWidth, innerHeight];
  const root = document.documentElement;
  const quads = [];
  for (let a = flatUp(el); a; a = flatUp(a)) {
    const s = getComputedStyle(a);
    if (s.display === 'contents') continue;
    const paint = paints(s);
    let x = s.overflowX !== 'visible', y = s.overflowY !== 'visible';
    if (a === root) {
      x = y = false;
    } else if (a === document.body && !bodyClips()) {
      x = y = false;
    }
    if (!paint && !x && !y) continue;
    const q = a.getBoundingClientRect();
    const face = facing(a);
    const quad = !face ? paddingQuad(a, s, q, paint || x, paint || y) : null;
    if (quad) {
      // Turned or skewed: cut to its padding box as shown, the bounds here
      // and each point tried inside it; clipped one way only, to the strip
      // of it on that axis, as text is read (clipBox).
      quads.push(quad);
      const us = quad.map(p => p[0]), vs = quad.map(p => p[1]);
      cl = Math.max(cl, us.length ? Math.min(...us) : Infinity);
      cr = Math.min(cr, us.length ? Math.max(...us) : -Infinity);
      ct = Math.max(ct, vs.length ? Math.min(...vs) : Infinity);
      cb = Math.min(cb, vs.length ? Math.max(...vs) : -Infinity);
      continue;
    }
    const sx = a.offsetWidth > 0 ? q.width / a.offsetWidth : 1;
    const sy = a.offsetHeight > 0 ? q.height / a.offsetHeight : 1;
    const side = (k, f) => face ? (parseFloat(s[`border${k}Width`]) || 0) * f : 0;
    const [left, right] = face && face[0] < 0 ? ['Right', 'Left'] : ['Left', 'Right'];
    const [top, bottom] = face && face[1] < 0 ? ['Bottom', 'Top'] : ['Top', 'Bottom'];
    if (paint || x) {
      cl = Math.max(cl, q.left + side(left, sx));
      cr = Math.min(cr, q.right - side(right, sx));
    }
    if (paint || y) {
      ct = Math.max(ct, q.top + side(top, sy));
      cb = Math.min(cb, q.bottom - side(bottom, sy));
    }
  }
  let rects = [...el.getClientRects()];
  if (!rects.length) rects = [el.getBoundingClientRect()];
  const passes = [[cl, ct, cr, cb, true], [0, 0, innerWidth, innerHeight, false]];
  const tried = new Set();
  const tryAt = (x, y, cut) => {
    const key = `${x},${y}`;
    if (tried.has(key) || (cut && !inQuads(quads, x, y))) return null;
    tried.add(key);
    const hit = hitAt(x, y);
    if (hit && inside(hit, el) && !labelledElsewhere(hit, el, controls)) {
      if (skip-- > 0) return null;
      return [x, y, hit, chainOf(hit, el)];
    }
    return null;
  };
  // In a turned clip, the box's part left inside every quad, exactly (a
  // narrow turned strip across a wide control), tried first: its middle,
  // then on toward each corner and the middle of each side. Points spread
  // over the box may all miss the strip.
  const strip = (l, t, w, h) => {
    let P = [[l, t], [l + w, t], [l + w, t + h], [l, t + h]];
    for (const Q of quads) P = Q.length ? cutTo(P, Q) : [];
    if (P.length < 3) return [];
    const mx = P.reduce((a, p) => a + p[0], 0) / P.length;
    const my = P.reduce((a, p) => a + p[1], 0) / P.length;
    const pts = [[mx, my]];
    P.forEach(([x1, y1], i) => {
      const [x2, y2] = P[(i + 1) % P.length];
      for (const k of [0.5, 0.8]) pts.push([mx + (x1 - mx) * k, my + (y1 - my) * k]);
      pts.push([mx + ((x1 + x2) / 2 - mx) / 2, my + ((y1 + y2) / 2 - my) / 2]);
    });
    return pts;
  };
  for (const [l0, t0, r0, b0, cut] of passes) {
    for (const r of rects) {
      const l = Math.max(l0, r.left), t = Math.max(t0, r.top);
      const w = Math.min(r0, r.right) - l, h = Math.min(b0, r.bottom) - t;
      if (w <= 0 || h <= 0) continue;
      const pts = cut && quads.length ? strip(l, t, w, h) : [];
      for (const [fx, fy] of FAN) pts.push([l + w * fx, t + h * fy]);
      for (const [x, y] of pts) {
        const got = tryAt(x, y, cut);
        if (got) return got;
      }
    }
  }
  return [null, null, null, null];
}"""
)

#: Where ``[x, y]``, in the element's own document, is on the page
#: (``toTop`` in :data:`_HIT_JS`), as ``[x, y]``; null for none.
_TO_TOP_JS = "(el, [x, y]) => {" + _HIT_JS + "return toTop(x, y);\n}"

#: Whether every frame around the element, up to the page, is shown as laid
#: out (``framePlain`` in :data:`_HIT_JS`): one not rendered (display none)
#: never shows the control, however long it is waited for.
_FRAMES_SHOWN_JS = (
    "el => {"
    + _HIT_JS
    + """
  for (let win = window; win !== win.top; win = win.parent) {
    let f = null;
    try {
      f = win.frameElement;
    } catch (e) {
      return false;
    }
    if (!f || !framePlain(f)) return false;
  }
  return true;
}"""
)

#: The element's box in its own document, as ``[left, top, width, height]``.
_RECT_JS = """el => {
  const r = el.getBoundingClientRect();
  return [r.left, r.top, r.width, r.height];
}"""

#: Whether an element (``this``) in a closed shadow root, out of reach of
#: the page's scripts, is shown as laid out: not transformed, set on a
#: motion path or filtered, and at an opacity above 0.
_CLOSED_BOX_JS = """function () {
  const s = getComputedStyle(this);
  return ![s.transform, s.translate, s.rotate, s.scale, s.offsetPath, s.filter]
    .some(v => v && v !== 'none')
    && (s.display === 'contents' || parseFloat(s.opacity) > 0);
}"""


#: Run on a slot in a closed shadow root (``this``), out of reach of the
#: page's scripts: whether what renders in it is hidden (the slot not
#: visible, or it or a box around it, up through the shadow host, not
#: displayed, at opacity 0, filtered to it, or clipping it to no width or
#: no height: on an axis it clips (an overflow other than visible there,
#: or paint containment), a padding box of no size on that axis, its
#: borders aside); if so, each node assigned to it, an element as well as
#: text, is marked in the set :data:`_LOOK_JS` reads (``closedHidden``), so
#: text slotted into a wrapper at opacity 0 is never read as shown. If not,
#: each node assigned, and each element and text in it, that a box around
#: it of some size clips away whole (none of its boxes, nor its text's,
#: inside the clip; a turned or skewed box's clip its padding box as shown,
#: on the axes it clips, :data:`_QUAD_JS`) is marked alone: a 5px slotted
#: wrapper inside the clip keeps no "Draft" set 80px past it, nor one set
#: absolutely in a positioned wrapper inside it (its containing block is
#: inside the clip); one whose containing block is outside escapes the
#: static boxes, as layout has it. Every other node keeps what the boxes
#: around the slot do to it (``closedClips``), so the reader keeps only the
#: characters the clip leaves, each glyph turned as shown, and none an
#: ellipsis there covers ("Rivera,A" of "Rivera,AnaLong" in a 10ch box). Under a
#: ``url()`` filter, which may hide or show it, each node assigned to it is
#: marked in ``closedUnknown`` instead: a read of it halts, while an empty
#: slot, or one whose nodes are never read, stops nothing.
_CLOSED_SLOT_HIDDEN_JS = (
    "function () {"
    + _FILTER_HIDES_JS
    + _PAINTS_JS
    + _HOLDS_FIXED_JS
    + _QUAD_JS
    + """
  let hidden = getComputedStyle(this).visibility !== 'visible', unknown = false;
  // A box around the slot whose text-overflow draws an ellipsis, as the
  // reader's clipBox takes one (``ells``): its content box's end edge on
  // screen, the ellipsis' width, and its lines as rendered, the text
  // slotted into it among them, all measured here, where the walk from a
  // slotted node never reaches; ``generated`` when ::before/::after text
  // on them leaves where they end unknown.
  const ellipsis = (e, s, [from, to], sx) => {
    const m = linear(e), rtl = s.direction === 'rtl';
    const leftward = rtl !== (!!m && m.a < 0);
    const pad = parseFloat(rtl ? s.paddingLeft : s.paddingRight) || 0;
    const ctx = document.createElement('canvas').getContext('2d');
    ctx.font = s.font;
    const width = (Math.ceil(ctx.measureText('\u2026').width * 64) + 1) / 64 * sx;
    const lines = [], range = document.createRange();
    // ::before/::after text of the box itself, or of any box in it, takes
    // room on its lines in flow ("XXX" after "Alpha Beta" in a 10ch box),
    // and one set absolutely that paints covers them (content "" with a
    // white background over the text), as the reader's generatedIn has it.
    const inFlow = c => ['::before', '::after'].some(w => generatedCounts(c, w));
    let generated = inFlow(e);
    const walk = node => {
      const kids = node.localName === 'slot' && node.assignedNodes({flatten: true}).length
        ? node.assignedNodes({flatten: true}) : [...node.childNodes];
      for (const c of kids) {
        if (c.nodeType === 3) {
          range.selectNodeContents(c);
          lines.push(...range.getClientRects());
        } else if (c.nodeType === 1 && getComputedStyle(c).display !== 'none') {
          lines.push(...c.getClientRects());
          generated = generated || inFlow(c);
          walk(c);
        }
      }
    };
    walk(e);
    return {leftward, width, generated,
      edge: leftward ? from + pad * sx : to - pad * sx,
      lines: lines.filter(q => q.width || q.height).map(q => ({left: q.left,
        top: q.top, right: q.right, bottom: q.bottom, width: q.width,
        height: q.height}))};
  };
  // Each box around the slot, up the walk, with how it clips.
  const boxes = [];
  for (let e = this; e && !hidden; e = domFlatUp(e)) {
    const s = getComputedStyle(e);
    if (s.display === 'none') {
      hidden = true;
    } else if (s.display !== 'contents') {
      if (filterUnknown(s.filter)) unknown = true;
      const r = e.getBoundingClientRect();
      const paint = /paint|strict|content/.test(s.contain);
      const cx = s.display !== 'inline' && (paint || s.overflowX !== 'visible');
      const cy = s.display !== 'inline' && (paint || s.overflowY !== 'visible');
      const b = k => parseFloat(s[`border${k}Width`]) || 0;
      const sx = e.offsetWidth > 0 ? r.width / e.offsetWidth : 1;
      const sy = e.offsetHeight > 0 ? r.height / e.offsetHeight : 1;
      const w = r.width - (b('Left') + b('Right')) * sx;
      const h = r.height - (b('Top') + b('Bottom')) * sy;
      hidden = parseFloat(s.opacity) <= 0 || filterZero(s.filter)
        || (cx && w <= 0.01) || (cy && h <= 0.01);
      // Turned or skewed: its padding box as shown, open on an axis it does
      // not clip on.
      const quad = (cx || cy) && !facing(e) ? paddingQuad(e, s, r, cx, cy) : null;
      const x = cx && [r.left + b('Left') * sx, r.right - b('Right') * sx];
      boxes.push({e, position: s.position, holds: holdsFixed(s),
        holdsAbs: holdsAbsolute(s), quad, x,
        y: cy && [r.top + b('Top') * sy, r.bottom - b('Bottom') * sy],
        ell: x && !quad && s.overflowX !== 'visible' && s.textOverflow !== 'clip'
          ? ellipsis(e, s, x, sx) : null});
    }
  }
  // What is left of the clip of every box around the slot that holds a
  // node entering it positioned ``pos``: a positioned box escapes static
  // ancestors (a fixed one all but a transformed or contained one). The
  // root's overflow, and the body's, may be the viewport's.
  const clipFor = pos => {
    const clip = [-Infinity, -Infinity, Infinity, Infinity], quads = [], ells = [];
    for (const {e, position, holds, holdsAbs, quad, x, y, ell} of boxes) {
      if (pos === 'fixed' && !holds) continue;
      if (pos === 'absolute' && !holdsAbs) continue;
      pos = position;
      if (e === document.documentElement || e === document.body) continue;
      if (quad) {
        quads.push(quad);
        continue;
      }
      if (x) [clip[0], clip[2]] = [Math.max(clip[0], x[0]), Math.min(clip[2], x[1])];
      if (y) [clip[1], clip[3]] = [Math.max(clip[1], y[0]), Math.min(clip[3], y[1])];
      if (ell) ells.push(ell);
    }
    return {clip, quads, ells};
  };
  // How node m, in (or as) slotted node n, enters the slot: positioned as
  // its containing block is. One set absolutely in a positioned box inside
  // n (a relative 5px wrapper) is held by that box, and so clipped with it,
  // however far it is set; one whose containing block is outside n
  // escapes the static boxes around the slot as n would.
  const entering = (m, n) => {
    let pos = m.nodeType === 1 ? getComputedStyle(m).position : 'static';
    for (let e = m === n ? null : domParentElement(m); e; e = domParentElement(e)) {
      const s = getComputedStyle(e);
      if (s.display !== 'contents'
          && !(pos === 'fixed' && !holdsFixed(s))
          && !(pos === 'absolute' && !holdsAbsolute(s))) {
        pos = s.position;
      }
      if (e === n) break;
    }
    return pos;
  };
  // The 2D part of the transforms of the boxes from the slot up to the
  // shadow root: what turns what renders in the slot, beyond the reach of
  // a walk from it (null on a motion path or in 3D).
  let chain = new DOMMatrix();
  for (let e = this; e && chain; e = domParentElement(e)) {
    const own = ownLinear(getComputedStyle(e));
    chain = own && own.multiply(chain);
  }
  chain = chain && [chain.a, chain.b, chain.c, chain.d, 0, 0];
  // A node clipped away whole by a box of some size ("Draft" set 80px
  // right of a 12px clip): no box of it, nor of the text in it, is left
  // inside the clip. Each such node is marked hidden on its own; each
  // other node keeps its clip (closedClips) for the reader, which keeps
  // only the characters of it the clip leaves ("In Error" of "In Error
  // Draft" cut to 8ch), each glyph's box turned as shown.
  const gone = document[Symbol.for('"""
    + _CLOSED_HIDDEN_KEY
    + """')];
  const away = (m, {clip: [l, t, r, d], quads}) => {
    const range = document.createRange();
    range.selectNodeContents(m);
    const rects = [...(m.nodeType === 1 ? m.getClientRects() : []),
      ...range.getClientRects()].filter(q => q.width > 0 && q.height > 0);
    return rects.length > 0 && !rects.some(q => quads.length
      ? shownArea([[q.left, q.top], [q.right, q.top], [q.right, q.bottom],
        [q.left, q.bottom]], quads, [l, t, r, d]) > 0.25
      : Math.min(r, q.right) > Math.max(l, q.left)
        && Math.min(d, q.bottom) > Math.max(t, q.top));
  };
  const keep = (m, held) => {
    if (closedClips) closedClips.set(m, Object.assign(closedClips.get(m) || {}, held));
  };
  const assigned = this.assignedNodes({flatten: true});
  for (const n of hidden ? [] : assigned) {
    keep(n, {chain});
    const held = clipFor(entering(n, n));
    if (gone && away(n, held)) {
      gone.add(n);
      continue;
    }
    keep(n, held);
    if (n.nodeType !== 1) continue;
    const walk = document.createTreeWalker(n, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    for (let m = walk.nextNode(); m; m = walk.nextNode()) {
      const its = clipFor(entering(m, n));
      if (gone && away(m, its)) gone.add(m);
      else keep(m, its);
    }
  }
  const key = hidden ? '"""
    + _CLOSED_HIDDEN_KEY
    + """' : unknown ? '"""
    + _CLOSED_UNKNOWN_KEY
    + """' : null;
  const set = key && document[Symbol.for(key)];
  if (set) {
    for (const n of assigned) set.add(n);
  }
  return hidden ? true : unknown ? 'unknown' : false;
}"""
)

#: Elements a ``disabled`` attribute disables (a fieldset's disables what is
#: in it, but for its first legend).
_DISABLES = frozenset({"button", "input", "select", "textarea", "option", "optgroup"})


#: Elements a ``<label>`` can label, an input unless ``type="hidden"``.
_LABELABLE = frozenset(
    {"button", "input", "meter", "output", "progress", "select", "textarea"}
)


def _attrs(node: Any) -> dict[str, str]:
    pairs = node.get("attributes", [])
    return dict(zip(pairs[::2], pairs[1::2]))


def _labelable(node: Any) -> bool:
    name = str(node.get("localName", "")).lower()
    if node.get("nodeType") != 1 or name not in _LABELABLE:
        return False
    return name != "input" or _attrs(node).get("type", "").strip().lower() != "hidden"


def _shown_role(attrs: dict[str, str]) -> str | None:
    """The role the browser gives an element of attributes ``attrs``: the
    first of its ``role`` tokens, split at any ASCII whitespace (a vertical
    tab too, as Blink splits them; never a no-break space) and in any case,
    that names a concrete role (:data:`_SHOWN_ROLES`), as ``shownRole``
    reads it: ``"img button"`` and ``"img\vbutton button"`` are ``img``."""
    tokens = re.split(r"[ \t\n\x0b\f\r]+", attrs.get("role", "").lower())
    return next((t for t in tokens if t in _SHOWN_ROLES), None)


def _main_summary(node: Any, parent: Any) -> bool:
    """Whether DevTools ``node``, a ``<summary>`` whose DOM parent is
    ``parent``, is the disclosure of a ``<details>``: its parent's first
    ``<summary>`` child. Any other summary is a box like a ``<div>``."""
    if parent is None or str(parent.get("localName", "")).lower() != "details":
        return False
    first = next(
        (
            k
            for k in parent.get("children", [])
            if k.get("nodeType") == 1
            and str(k.get("localName", "")).lower() == "summary"
        ),
        None,
    )
    return first is not None and first.get("backendNodeId") == node.get("backendNodeId")


def _is_control(node: Any, parent: Any = None) -> bool:
    """Whether DevTools ``node`` (of DOM parent ``parent``) is a control of
    its own, as the hold of the hit finds it (``control``,
    :data:`_HOLD_HIT_JS`): a button, select or textarea, a ``<details>``'
    first summary (:func:`_main_summary`; a ``<summary>`` anywhere else,
    a "+" over a button named "One", is the button's), an input not
    hidden, a link with an ``href``, an element whose role
    (:func:`_shown_role`, its first valid token: a ``<span role="img
    button">`` in a button is an image, the button's) is interactive
    (:data:`_INTERACTIVE_ROLES`), or a label for a control (a ``for`` set,
    or a labelable element in it): a press on it toggles that control."""
    if node.get("nodeType") != 1:
        return False
    attrs = _attrs(node)
    name = str(node.get("localName", "")).lower()
    if name == "summary":
        if _main_summary(node, parent):
            return True
    elif name in _INTERACTIVE_TAGS:
        return True
    if name == "input" and attrs.get("type", "").strip().lower() != "hidden":
        return True
    if name == "a" and "href" in attrs:
        return True
    if name == "label":
        if "for" in attrs:
            return True
        stack = list(node.get("children", []))
        while stack:
            n = stack.pop()
            if _labelable(n):
                return True
            stack.extend(n.get("children", []))
    return _shown_role(attrs) in _INTERACTIVE_ROLES


def _closed_control(node: Any) -> bool:
    """Whether what DevTools hit (:data:`FlatHit`) is a control inside a
    closed shadow root, where the page's scripts see only its host."""
    return isinstance(node, tuple) and bool(node[2])


#: Run on an element (``this``), in a closed shadow root too: ``[gone,
#: shown, before, after]``, ``gone`` when it and all in it render nothing
#: (not displayed, or a box at opacity 0 or filtered to it), ``shown`` when
#: text right in it is visible (``visibility`` neither hidden nor
#: collapse), ``before`` and ``after`` the text its ``::before`` and
#: ``::after`` show ('' for none, or for one not displayed, hidden, or at
#: opacity 0 or filtered to it). Text it cannot read (a counter's, or
#: under a ``url()`` filter) throws: DevTools answers no value.
_TEXT_SHOWN_JS = (
    "function () {"
    + _FILTER_HIDES_JS
    + _CONTENT_TEXT_JS
    + """
  const s = getComputedStyle(this);
  const gone = s.display === 'none' || (s.display !== 'contents'
    && (parseFloat(s.opacity) <= 0 || filterZero(s.filter)));
  const generated = which => {
    const p = getComputedStyle(this, which);
    if (!p.content || ['none', 'normal'].includes(p.content)
        || p.display === 'none' || p.visibility !== 'visible') return '';
    if (filterUnknown(p.filter)) throw new Unreadable('url() filter');
    if (parseFloat(p.opacity) <= 0 || filterZero(p.filter)) return '';
    return contentText(this, p.content);
  };
  return [gone, s.visibility === 'visible', generated('::before'),
    generated('::after')];
}"""
)


#: ``setting(st)``: how text is set in a box of computed style ``st``,
#: every computed style but those that only paint where the text already
#: is (a hover's highlight: any color, which many follow, box shadows,
#: outline, underline, cursor, and the transitions that ease them in). A
#: text-indent or a text-align-last sliding "Save" out of its own clipped
#: box leaves the button blank, its quads and clip unchanged. The text's
#: own color and the box's opacity count only as clear or not: a label
#: turned clear, or faded to opacity 0, is hidden; one dimmed to 0.8 still
#: reads. And whether its text puts any ink down (``inked``,
#: :data:`_INK_JS`): a clear "Save" shown by its shadow alone is hidden
#: once the hover takes the shadow away, or moves it. Any text's shadows
#: count where they fall and whether they paint, their hues not: an inked
#: "SaveDrop" indented out of its clip shows by its shadows alone just as
#: well. ``digest(text)``: two
#: 32-bit hashes of it, kept short.
_SETTING_JS = """
  const PAINT_ONLY = new RegExp('(^|-)color$|^(cursor|outline(-.*)?'
    + '|box-shadow|text-shadow|text-decoration(-(line|style|thickness))?'
    + '|-webkit-text-decorations-in-effect|text-underline-(offset|position)'
    + '|transition(-.*)?|animation(-.*)?)$');
  const CLEAR = {color: clearInk, '-webkit-text-fill-color': clearInk,
    opacity: v => parseFloat(v) <= 0};
  const setting = st => {
    const out = [];
    // Text shows where its shadows fall too, its fill clear or set out of
    // its clip: their offsets, blur and spread place what is read
    // ("SaveDrop" in a 4ch clip, its shadow moved 4ch left, shows "Drop"),
    // their colors not.
    const COLORS = new RegExp('(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)'
      + '\\\\([^)]*\\\\)|transparent', 'g');
    // Each shadow apart, as where it falls and whether it paints at all
    // (its color clear or not, its hue not): "SaveDrop" whose shadow at 0
    // paints and whose one 4ch left is clear shows "Save"; the two
    // trading which paints shows "Drop", offsets and ink alike.
    const shadows = v => v.split(/,(?![^(]*\\))/).map(sh => {
      const c = inkColors(sh)[0];
      const at = sh.replace(COLORS, '').trim().replace(/\\s+/g, ' ');
      return `${!!c && !clearInk(c)} ${at}`;
    }).join(',');
    for (let i = 0; i < st.length; i++) {
      const k = st.item(i), v = st.getPropertyValue(k);
      if (CLEAR[k]) out.push(`${k}:${CLEAR[k](v)}`);
      else if (k === 'text-shadow') out.push(`${k}:${shadows(v)}`);
      else if (!k.startsWith('--') && !PAINT_ONLY.test(k)) out.push(`${k}:${v}`);
    }
    out.push(`ink:${inked(st)}`);
    return out.join(';');
  };
  // Kept short, as two 32-bit hashes of it.
  const digest = s => {
    let a = 0x811c9dc5, b = 0x01000193;
    for (let i = 0; i < s.length; i++) {
      const c = s.charCodeAt(i);
      a = Math.imul(a ^ c, 0x01000193) >>> 0;
      b = (Math.imul(b, 31) + c) >>> 0;
    }
    return a.toString(16) + b.toString(16);
  };
"""

#: Run on an element (``this``), in a closed shadow root too: where its
#: ``::before`` or ``::after`` (``which``), drawn in DevTools' content
#: ``quads`` (each eight numbers, on the viewport), shows: ``[x, y,
#: height, dx, dy]`` of the quads of it left inside every box around it
#: that clips it (its own box too, unless the text is set out of it, as
#: :data:`_LOOK_JS` cuts generated text), all of them together: a second
#: line shown on hover is more of the label. ``dx, dy`` their offset
#: from ``origin``, the top left corner of the control it is pressed as (or
#: of the element hit), in whole pixels, then ``cx, cy, cw, ch``, what of
#: its bounds every such box leaves, from ``origin`` too: a 5ch span
#: clipping a "Share all" widened to 9ch on hover shows more of it, the
#: text where it was; null for none: one clipped outside
#: its button is no part of the label. A "SaveDrop" shifted 4ch left in a
#: 4ch button, "Save" to "Drop" on show, moves by that offset, the pseudo
#: itself or any box between it and the button moved (a span sliding in
#: the button carries its ::before with it), while a page scrolled under
#: an unchanged button moves both alike. Last, a digest of how its text
#: is set in its box and the element's: every computed style but those
#: that only paint where the text is (a hover's colors, shadows, outline,
#: cursor): "SaveDrop" slid 4ch left by a text-indent on hover, or "Save"
#: set right by a text-align-last, its box held, shows other text.
_PSEUDO_PLACE_JS = (
    "function (which, quads, origin) {"
    + _LOOK_JS
    + _SETTING_JS
    + """
  const clip = clipBox(this, true, getComputedStyle(this, which).position);
  const own = {left: origin[0], top: origin[1]};
  // Every quad left shown, one per line it is set on: a second line that
  // shows on hover ("Share" to "Share all") widens what is shown.
  let x0 = Infinity, y0 = Infinity, y1 = -Infinity;
  let l = Infinity, t = Infinity, r = -Infinity, b = -Infinity;
  for (const q of quads) {
    const P = [[q[0], q[1]], [q[2], q[3]], [q[4], q[5]], [q[6], q[7]]];
    if (shownArea(P, clip.quads, clip) > 0.25) {
      const xs = P.map(p => p[0]), ys = P.map(p => p[1]);
      x0 = Math.min(x0, ...xs);
      y0 = Math.min(y0, ...ys);
      y1 = Math.max(y1, ...ys);
      l = Math.min(l, Math.max(clip[0], Math.min(...xs)));
      t = Math.min(t, Math.max(clip[1], Math.min(...ys)));
      r = Math.max(r, Math.min(clip[2], Math.max(...xs)));
      b = Math.max(b, Math.min(clip[3], Math.max(...ys)));
    }
  }
  if (x0 === Infinity) return null;
  // How its text is set in its box, and the element's (setting).
  const set = digest([getComputedStyle(this, which), getComputedStyle(this)]
    .map(setting).join('|'));
  return [x0, y0, y1 - y0, Math.round(x0 - own.left), Math.round(y0 - own.top),
    Math.round(l - own.left), Math.round(t - own.top), Math.round(r - l),
    Math.round(b - t), set];
}"""
)


#: Run on an element (``this``), in a closed shadow root too: a digest of
#: how text is set in it (:data:`_SETTING_JS`) and how far it and each box
#: it renders in is scrolled (``scrolls``, :data:`_SCROLLED_JS` of each up
#: the composed tree): ordinary text in a closed shadow root's 4ch button,
#: "SaveDrop" slid 4ch left by a text-indent on hover, or scrolled 4ch, in
#: the button or a box around it, shows "Drop", its nodes and box held.
_SETTING_OF_JS = (
    "function (scrolls) {"
    + _INK_JS
    + _SETTING_JS
    + """
  return digest(`${setting(getComputedStyle(this))};scroll:${scrolls}`);
}"""
)

#: Run on an element (``this``), in a closed shadow root too: how far it is
#: scrolled, ``"left,top"``; null for its document's own scrolling box,
#: which moves the control with all else, never what shows in it. A body
#: scrolled apart from it (the html element scrolling the page) counts.
_SCROLLED_JS = """function () {
  if (this === this.ownerDocument.scrollingElement) return null;
  return `${this.scrollLeft},${this.scrollTop}`;
}"""


#: Run on an element (``this``), in a closed shadow root too: its box's top
#: left corner on the viewport, ``[x, y]``.
_CORNER_JS = """function () {
  const r = this.getBoundingClientRect();
  return [r.left, r.top];
}"""


def _drawn_first(a: Sequence[float], b: Sequence[float]) -> bool:
    """Whether text placed at ``a`` (``[x, y, height]``) is read before text
    at ``b``: on a line above it, else left of it on its line (middles
    within half a line's height)."""
    if abs((a[1] + a[2] / 2) - (b[1] + b[2] / 2)) < max(a[2], b[2]) / 2:
        return a[0] <= b[0]
    return a[1] < b[1]


def _flat_text(
    node: Any,
    nodes: Mapping[int, Any],
    style: Callable[[int], tuple[bool, bool, str, str]] | None = None,
) -> str:
    """The text DevTools ``node`` renders, in flat tree order, case and
    spacing kept: a shadow host's shadow root in place of its children, a
    slot's assigned nodes (``nodes`` by ``backendNodeId``) in place of its
    own. With ``style`` (an element's ``backendNodeId`` to its ``[gone,
    shown, before, after]``, :data:`_TEXT_SHOWN_JS`), only the text that
    shows, its ``::before`` and ``::after`` text in their places: a
    ``hidden`` "Preview" beside "Open" is left out, so the two trading
    places on hover is another label, as is a ``::before`` turning "Open"
    to "Preview"."""
    out: list[str] = []
    stack: list[tuple[Any, bool]] = [(node, True)]
    while stack:
        n, shown = stack.pop()
        if isinstance(n, str):
            out.append(n)
            continue
        if n.get("nodeType") == 3 and shown:
            out.append(str(n.get("nodeValue", "")))
        before = after = ""
        if n.get("nodeType") == 1 and style is not None:
            gone, shown, before, after = style(n["backendNodeId"])
            if gone:
                continue
        kids = n.get("shadowRoots") or n.get("children", [])
        if n.get("localName") == "slot" and n.get("distributedNodes"):
            kids = [
                nodes[d["backendNodeId"]]
                for d in n["distributedNodes"]
                if d.get("backendNodeId") in nodes
            ]
        out.append(before)
        stack.append((after, shown))
        stack.extend((kid, shown) for kid in reversed(kids))
    return "".join(out)


@contextlib.contextmanager
def _object_group(devtools: Any, group: str) -> Iterator[str]:
    """``group``, for every remote object DevTools hands back in the block
    to be put in: all of them let go as it ends, however it ends (a call
    that fails after DevTools handed some back leaves none held); a
    session already gone holds none to let go."""
    from playwright.sync_api import Error as PlaywrightError

    try:
        yield group
    finally:
        with contextlib.suppress(PlaywrightError):
            devtools.send("Runtime.releaseObjectGroup", {"objectGroup": group})


def _flat_tree_node(devtools: Any, px: float, py: float) -> FlatHit | None:
    """What the browser hits at ``(px, py)`` in the page's viewport, as
    :data:`FlatHit`: the element there (its ``backendNodeId``, in a closed
    shadow root too), the text of the control it is in, else its own
    (:func:`_flat_text`, only what shows: a button whose "Open" turns
    "Preview" in place, keeping its nodes, or a hidden "Preview" trading
    places with it, is another, the pointer on its "+" icon too), and
    whether it or a box around it inside a closed shadow root, up through
    the slot a light-DOM node renders in too, is a control of its own
    (:func:`_is_control`), when it and every
    element it renders in up to the page's root takes a press and shows, as
    Chromium's DOM tree has it: the slot a node renders in, in a closed
    shadow root too (where ``assignedSlot`` is null to the page's scripts,
    so a walk there skips the box around the slot), and the frame around
    each document. None inert or disabled (a ``disabled`` button, input,
    select, textarea, option or optgroup; a ``disabled`` fieldset but for
    its first legend), the nearest ``aria-disabled`` not "true", and each
    element in a closed shadow root shown as laid out
    (:data:`_CLOSED_BOX_JS`). None when not, or when the browser answers
    none of it; a hit in a control inside a closed shadow root that is
    disabled, in a disabled fieldset, inert or aria-disabled, or not shown
    as laid out (it or a box around it transformed, faded or filtered), is
    a hit that takes no press (a row is pressed beside it)."""
    with _object_group(devtools, "openadapt-flat") as group:
        return _flat_hit(devtools, px, py, group)


def _flat_hit(devtools: Any, px: float, py: float, group: str) -> FlatHit | None:
    """:func:`_flat_tree_node`, each remote object DevTools hands back put
    in ``group``."""
    from playwright.sync_api import Error as PlaywrightError

    unanswered = (PlaywrightError, KeyError, TypeError)
    try:
        # DevTools hit-tests in the document's coordinates: the page's
        # scroll is added to the point in the viewport.
        view = devtools.send("Page.getLayoutMetrics")["cssVisualViewport"]
        hit = devtools.send(
            "DOM.getNodeForLocation",
            {
                "x": round(px + view["pageX"]),
                "y": round(py + view["pageY"]),
                "includeUserAgentShadowDOM": False,
            },
        )["backendNodeId"]
        root = devtools.send("DOM.getDocument", {"depth": -1, "pierce": True})["root"]
    except unanswered:
        return None
    nodes: dict[int, Any] = {}
    up: dict[int, int] = {}
    # Each node's DOM parent (a <summary> is a control only as its
    # <details>' first: _is_control).
    dom_up: dict[int, int] = {}
    closed: set[int] = set()
    stack: list[tuple[Any, int | None, bool]] = [(root, None, False)]
    while stack:
        node, parent, hidden = stack.pop()
        key = node["backendNodeId"]
        nodes[key] = node
        slot = node.get("assignedSlot")
        if slot:
            up[key] = slot["backendNodeId"]
        elif parent is not None:
            up[key] = parent
        if hidden:
            closed.add(key)
        for shadow in node.get("shadowRoots", []):
            stack.append(
                (shadow, key, hidden or shadow.get("shadowRootType") == "closed")
            )
        for child in node.get("children", []):
            dom_up[child["backendNodeId"]] = key
            stack.append((child, key, hidden))
        # A press on ::before/::after text hits the pseudo-element: it
        # renders in its element, whose own style the walk takes.
        for pseudo in node.get("pseudoElements", []):
            stack.append((pseudo, key, False))
        if "contentDocument" in node:
            stack.append((node["contentDocument"], key, hidden))
    if hit not in nodes:
        return None
    key: int | None

    # Whether the hit is in a control inside a closed shadow root, up
    # through the slot a light-DOM node renders in too: a "+" slotted into
    # a closed root's switch is on the switch.
    def is_control(key: int) -> bool:
        return _is_control(nodes[key], nodes[dom_up[key]] if key in dom_up else None)

    control, key = False, hit
    while key is not None and not control:
        control = key in closed and is_control(key)
        key = up.get(key)
    # The text of the control the hit is in (its "+" icon renders in a
    # button whose "Open" may turn "Preview"), else the hit's own: only
    # what shows of it.
    shown, key = nodes[hit], hit
    while key is not None:
        if is_control(key):
            shown = nodes[key]
            break
        key = up.get(key)
    # A hit on ::before/::after text of no control reads its element's:
    # Chromium 159 resolves a pseudo-element to a CSSPseudoElement, no
    # element whose style a script can take.
    while shown.get("pseudoType") and shown["backendNodeId"] in up:
        shown = nodes[up[shown["backendNodeId"]]]
    aimed = shown["backendNodeId"]
    styles: dict[int, tuple[bool, bool, str, str]] = {}
    control_box: list[float] = []
    in_closed: dict[int, bool] = {}
    scrolled: dict[int, str | None] = {}

    def renders_closed(key: int) -> bool:
        # Whether a node renders inside a closed shadow root: in one, or a
        # light-DOM node slotted (up through its slot) into one, whose
        # text the closed control shows all the same.
        seen: list[int] = []
        at: int | None = key
        found = False
        while at is not None:
            if at in in_closed:
                found = in_closed[at]
                break
            seen.append(at)
            if at in closed:
                found = True
                break
            at = up.get(at)
        for k in seen:
            in_closed[k] = found
        return found

    def call(object_id: str, js: str, *args: Any) -> Any:
        return devtools.send(
            "Runtime.callFunctionOn",
            {
                "objectId": object_id,
                "functionDeclaration": js,
                "arguments": [{"value": a} for a in args],
                "returnByValue": True,
            },
        )["result"]["value"]

    def scrolls(key: int) -> str:
        # How far each element a node renders in is scrolled, up the tree
        # Chromium lays out (the slot it is assigned to, in a closed shadow
        # root too, and every box around that slot), but the page's own
        # scrolling box: an 8ch button slotted into a 4ch clip of an outer
        # closed root, scrolled on hover, shows "Drop".
        out: list[str] = []
        at: int | None = key
        while at is not None:
            node = nodes[at]
            if node.get("nodeType") == 1 and not node.get("pseudoType"):
                if at not in scrolled:
                    held = devtools.send(
                        "DOM.resolveNode", {"backendNodeId": at, "objectGroup": group}
                    )["object"]["objectId"]
                    scrolled[at] = call(held, _SCROLLED_JS)
                    devtools.send("Runtime.releaseObject", {"objectId": held})
                if scrolled[at] is not None:
                    out.append(str(scrolled[at]))
            at = up.get(at)
        return "/".join(out)

    def style(key: int) -> tuple[bool, bool, str, str]:
        # Each ::before/::after text where it is drawn (DevTools' quads for
        # the pseudo-element): one clipped away outside the element (or a
        # box around it) shows none of it, and the two read in the order
        # drawn, so trading places as the pointer comes is another label.
        if key not in styles:
            found = devtools.send(
                "DOM.resolveNode", {"backendNodeId": key, "objectGroup": group}
            )
            object_id = found["object"]["objectId"]
            gone, visible, before, after = call(object_id, _TEXT_SHOWN_JS)
            # How text is set in each element of the closed root it renders
            # in (its own and its boxes', a light-DOM span slotted into it
            # too): a hover sliding ordinary text out of a clip by a
            # text-indent, or turning its ink clear, shows other text, its
            # nodes held.
            set_in = (
                ""
                if gone or not renders_closed(key)
                else call(object_id, _SETTING_OF_JS, scrolls(key))
            )
            texts = {"before": str(before), "after": str(after)}
            places: dict[str, Any] = {}
            for pseudo in nodes[key].get("pseudoElements", []):
                which = pseudo.get("pseudoType")
                if which not in texts or not texts[which]:
                    continue
                quads = devtools.send(
                    "DOM.getContentQuads", {"backendNodeId": pseudo["backendNodeId"]}
                ).get("quads", [])
                if not quads:
                    continue
                if not control_box:
                    # The control's own corner (the element hit, with none):
                    # generated text is placed from it, whatever box between
                    # moved.
                    corner = shown["backendNodeId"]
                    while nodes[corner].get("pseudoType") or (
                        nodes[corner]["nodeType"] != 1
                    ):
                        corner = up[corner]
                    held = devtools.send(
                        "DOM.resolveNode",
                        {"backendNodeId": corner, "objectGroup": group},
                    )["object"]["objectId"]
                    control_box.extend(call(held, _CORNER_JS))
                    devtools.send("Runtime.releaseObject", {"objectId": held})
                places[which] = call(
                    object_id, _PSEUDO_PLACE_JS, f"::{which}", quads, control_box
                )
                if places[which] is None:
                    texts[which] = ""
                else:
                    # Where in its element it is drawn: generated text that
                    # slides within a clipping button ("Save" to "Drop" of
                    # "SaveDrop") shows other text, its string alike.
                    dx, dy, cx, cy, cw, ch, setting = places[which][3:10]
                    texts[which] += (
                        f"\u2063@{dx},{dy}:{cx},{cy},{cw}x{ch}:{setting}\u2063"
                    )
            devtools.send("Runtime.releaseObject", {"objectId": object_id})
            first, last = texts["before"], texts["after"]
            if (
                first
                and last
                and places.get("before")
                and places.get("after")
                and not _drawn_first(places["before"], places["after"])
            ):
                first, last = last, first
            if set_in:
                first = f"\u2063#{set_in}\u2063{first}"
            styles[key] = (bool(gone), bool(visible), first, last)
        return styles[key]

    try:
        text = _flat_text(shown, nodes, style)
        held = _hit_held(devtools, nodes, up, hit, aimed)
    except unanswered + (ValueError,):
        return None
    # A disabled control inside a closed shadow root (disabled, in a
    # disabled fieldset, inert or aria-disabled) is a hit that takes no
    # press: a row is pressed beside it.
    pressless = (hit, text, True, False, held) if control else None
    aria: bool | None = None
    key = hit
    below: int | None = None
    while key is not None:
        node = nodes[key]
        if node["nodeType"] == 1:
            pairs = node.get("attributes", [])
            attrs = dict(zip(pairs[::2], pairs[1::2]))
            if "inert" in attrs:
                return pressless
            name = str(node.get("localName", "")).lower()
            if "disabled" in attrs and name in _DISABLES:
                return pressless
            if "disabled" in attrs and name == "fieldset":
                legend = next(
                    (
                        c["backendNodeId"]
                        for c in node.get("children", [])
                        if c.get("nodeType") == 1
                        and str(c.get("localName", "")).lower() == "legend"
                    ),
                    None,
                )
                if legend is None or legend != below:
                    # A disabled fieldset inside a closed shadow root is a
                    # group of controls that take no press: passed over too.
                    if pressless is None and key in closed:
                        return hit, text, True, False, held
                    return pressless
            # Only "true" or "false" (any case) says; "" is unset.
            said = attrs.get("aria-disabled", "").lower()
            if aria is None and said in ("true", "false"):
                aria = said == "true"
            if key in closed:
                try:
                    found = devtools.send(
                        "DOM.resolveNode", {"backendNodeId": key, "objectGroup": group}
                    )
                    shown = devtools.send(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": found["object"]["objectId"],
                            "functionDeclaration": _CLOSED_BOX_JS,
                            "returnByValue": True,
                        },
                    )["result"].get("value")
                    devtools.send(
                        "Runtime.releaseObject",
                        {"objectId": found["object"]["objectId"]},
                    )
                except unanswered:
                    return None
                if shown is not True:
                    # A control inside the closed root, transformed, faded
                    # or filtered, or in a box that is: a row is pressed
                    # beside it, nothing on it; anything else halts.
                    return pressless
        below, key = key, up.get(key)
    if aria is True:
        return pressless
    return hit, text, control, True, held


def _pseudo_owner(root: Any, key: int) -> int:
    """DevTools node ``key`` of document ``root``, or the element it is
    generated on when it is a pseudo-element (``::before``, ``::after``, a
    ``::marker`` of one too)."""
    owner: dict[int, int] = {}
    stack = [root]
    while stack:
        node = stack.pop()
        for pseudo in node.get("pseudoElements", []):
            owner[pseudo["backendNodeId"]] = node["backendNodeId"]
        stack.extend(
            node.get("pseudoElements", [])
            + node.get("shadowRoots", [])
            + node.get("children", [])
        )
        if "contentDocument" in node:
            stack.append(node["contentDocument"])
    while key in owner:
        key = owner[key]
    return key


def _closed_roots_held(root: Any, hit: int) -> list[int]:
    """The closed shadow roots (``backendNodeId``) of DevTools document
    ``root`` the hold of ``hit`` reads (:data:`_HOLD_HIT_JS`): each one the
    hit renders in, up the flat tree (the slot a node renders in, in a
    closed root too) to its document, and each one inside the control it is
    in (:func:`_is_control`; the hit itself with none), whose label it may
    hold. None beside them: the walk never resolves a sibling component's
    root."""
    nodes: dict[int, Any] = {}
    up: dict[int, int] = {}
    dom_up: dict[int, int] = {}
    stack: list[tuple[Any, int | None]] = [(root, None)]
    while stack:
        node, parent = stack.pop()
        key = node["backendNodeId"]
        nodes[key] = node
        slot = node.get("assignedSlot")
        if slot:
            up[key] = slot["backendNodeId"]
        elif parent is not None:
            up[key] = parent
        for kid in node.get("children", []):
            dom_up[kid["backendNodeId"]] = key
        for kid in (
            node.get("shadowRoots", [])
            + node.get("children", [])
            + node.get("pseudoElements", [])
        ):
            stack.append((kid, key))
        if "contentDocument" in node:
            stack.append((node["contentDocument"], key))
    closed = lambda n: n.get("shadowRootType") == "closed"  # noqa: E731
    found: list[int] = []
    if hit not in nodes:
        return found
    control: int | None = None
    key: int | None = hit
    while key is not None and nodes[key].get("nodeType") != 9:
        if closed(nodes[key]):
            found.append(key)
        if control is None and _is_control(
            nodes[key], nodes[dom_up[key]] if key in dom_up else None
        ):
            control = key
        key = up.get(key)
    below = [nodes[hit if control is None else control]]
    while below:
        node = below.pop()
        for shadow in node.get("shadowRoots", []):
            if closed(shadow) and shadow["backendNodeId"] not in found:
                found.append(shadow["backendNodeId"])
        below.extend(node.get("shadowRoots", []) + node.get("children", []))
    return found


def _hit_held(
    devtools: Any, nodes: dict[int, Any], up: dict[int, int], hit: int, aimed: int
) -> tuple[Any, ...]:
    """What holds DevTools' hit ``hit`` where it is, for the press to find
    again: every node from it up the flat tree (``up``: the slot it renders
    in, in a closed shadow root too, each shadow root and host, each frame),
    and what Chromium makes of the control ``aimed`` (the hit with none)
    for assistive technology (:func:`_accessible`). A component put in place
    of a box around the hit, its closed root attached while it was detached
    (so DevTools pushed none), holding a button the hit now renders in, is
    another chain; a label that turns in a way no script reads is another
    name."""
    chain: list[int] = []
    key: int | None = hit
    while key is not None:
        chain.append(key)
        key = up.get(key)
    # The element the control is: a hit on ::before text, or on text, is its
    # element's.
    key = aimed
    while key in up and (
        nodes[key].get("pseudoType") or nodes[key].get("nodeType") != 1
    ):
        key = up[key]
    return tuple(chain), _accessible(devtools, key)


def _accessible(devtools: Any, key: int) -> tuple[Any, ...]:
    """What Chromium makes of DevTools node ``key`` for assistive
    technology: its role, its name and its description as the browser
    computes them (``Accessibility.getPartialAXTree``: a ``<label for>``,
    an IDREF holding a no-break space, ``ariaLabelledByElements``,
    ``aria-describedby``, a quote whose depth a ``no-open-quote`` before it
    moves, through closed shadow roots), and the text laid out in it and in
    each node its name and description come from
    (``DOMSnapshot.captureSnapshot``: a counter drawn in a labelling span,
    which the name leaves out, turned 1 to 2 is another label)."""
    found = devtools.send(
        "Accessibility.getPartialAXTree",
        {"backendNodeId": key, "fetchRelatives": False},
    )["nodes"]
    ax = next((n for n in found if n.get("backendDOMNodeId") == key), {})
    value = lambda field: (ax.get(field) or {}).get("value")  # noqa: E731
    sources = [key]
    related = [p.get("value") or {} for p in ax.get("properties", [])]
    for source in (ax.get("name") or {}).get("sources", []):
        related += [source.get("attributeValue") or {}]
        related += [source.get("nativeSourceValue") or {}]
    for held in related:
        sources += [n["backendDOMNodeId"] for n in held.get("relatedNodes", [])]
    snapshot = devtools.send("DOMSnapshot.captureSnapshot", {"computedStyles": []})
    strings = snapshot["strings"]
    laid: dict[int, list[str]] = {k: [] for k in sources}
    for doc in snapshot["documents"]:
        ids, parents = doc["nodes"]["backendNodeId"], doc["nodes"]["parentIndex"]
        layout = doc["layout"]
        for at, text in zip(layout["nodeIndex"], layout["text"]):
            if text < 0:
                continue
            # Each node it is laid out under that a name comes from.
            node = at
            while node >= 0:
                if ids[node] in laid:
                    laid[ids[node]].append(strings[text])
                node = parents[node]
    return (
        ax.get("ignored"),
        value("role"),
        value("name"),
        value("description"),
        tuple((k, tuple(laid[k])) for k in sources),
    )


#: Whether ``el``, pressed at ``[x, y]`` in its own document, ``[px, py]``
#: on the page, where ``hit`` was hit before the pointer came, is still
#: there as it was: still on the page (in list row ``row``, when given), each
#: frame around it still where it was (``offsets``, one by one: two frames
#: moving opposite ways still move the press), shown and hit there, and the
#: elements from the one hit there up to ``el`` (``row``) still ``chain``,
#: those from ``hit`` up before. Anything a hover brings up or puts there
#: instead (a label, a Preview button, inside ``el`` or not), or wraps
#: around ``hit`` in place, is another element hit or another chain; a label
#: around it that takes another control as the pointer comes (``for`` set
#: on hover) keeps the chain, and is found again (``labelledElsewhere``).
_STILL_HIT_JS = (
    "(el, [hit, chain, row, x, y, px, py, offsets, controls]) => {"
    + _HIT_JS
    + """
  if (!el.isConnected || !hit.isConnected || !chain) return false;
  if (row && (!row.isConnected || !inside(el, row))) return false;
  const at = toTop(x, y);
  if (!at || Math.abs(at[0] - px) > 0.01 || Math.abs(at[1] - py) > 0.01) return false;
  if (at[2].length !== offsets.length || at[2].some(([ox, oy], i) =>
      Math.abs(ox - offsets[i][0]) > 0.01 || Math.abs(oy - offsets[i][1]) > 0.01)) {
    return false;
  }
  const now = chainOf(hitAt(x, y), row || el);
  return !!now && now.length === chain.length && now.every((e, i) => e === chain[i])
    && chain[0] === hit && inside(hit, el) && !labelledElsewhere(hit, el, controls);
}"""
)

#: Whether the element ``hit`` takes a press, as does every element up from
#: it to the root, and on through each frame around it to the page's root:
#: none :disabled (a disabled fieldset's buttons too, but for what is in
#: its first legend, as the button there is not) or inert, none from
#: ``hit`` to ``top`` (the control, or its list row) aria-disabled "true",
#: and from ``top`` up, the nearest aria-disabled not "true" (a button's
#: "false" overrides a "true" above it, as the accessibility tree has it).
#: A disabled button inside a plain span is pressed, not the span; a span in
#: a box that is aria-disabled is pressed in it.
_HIT_PRESSABLE_JS = (
    "(hit, top) => {"
    + _HIT_JS
    + """
  let e = hit, below = true, aria = null, prev = null;
  while (e) {
    const own = domAriaDisabled(e);
    if (domHasAttr(e, 'inert')) return false;
    if (domMatches(e, ':disabled') && !(e.localName === 'fieldset' && prev
        && prev === [...e.children].find(c => c.localName === 'legend'))) {
      return false;
    }
    if (e === top) below = false;
    if (own !== null && aria === null && !below) aria = own;
    if (own && (below || e === top)) return false;
    let up = flatUp(e);
    if (!up) {
      const view = e.ownerDocument.defaultView;
      if (!view || view === view.top) break;
      try {
        up = view.frameElement;
      } catch (err) {
        return false;
      }
      if (!up) return false;
    }
    prev = e;
    e = up;
  }
  return aria !== true;
}"""
)


#: What the browser says when a frame or document went away under a handle.
_GONE_ERRORS = (
    "Frame was detached",
    "Execution context was destroyed",
    "Target page, context or browser has been closed",
    "Target closed",
    "Element is not attached to the DOM",
)

#: Whether an element and every element in it (in its shadow root too)
#: take a press, each as :data:`_HIT_PRESSABLE_JS` has it up to the
#: element: asked of a control with no point in view, where what a pointer
#: brought near it would come onto cannot be told.
_ALL_PRESSABLE_JS = (
    "el => {\n  const pressable = "
    + _HIT_PRESSABLE_JS
    + """;
  const all = [el];
  for (let i = 0; i < all.length; i++) {
    const n = all[i];
    all.push(...(n.shadowRoot ? n.shadowRoot.children : []), ...n.children);
  }
  return all.every(e => pressable(e, el));
}"""
)

#: Whether a control takes a press: not :disabled, and no aria-disabled
#: "true" on it or, nearest first, up the tree it renders in, nor up its
#: DOM parents and shadow hosts, as Playwright takes it (Playwright's own
#: ``is_enabled`` walks ``parentElement``, which a form's control named
#: "parentElement" turns back on itself: it is never asked).
_PRESSABLE_JS = (
    "el => {"
    + _UP_JS
    + """
  if (domMatches(el, ':disabled')) return false;
  const nearest = up => {
    for (let e = el; e; e = up(e)) {
      const own = domAriaDisabled(e);
      if (own !== null) return !own;
    }
    return true;
  };
  return nearest(domFlatUp)
    && nearest(e => domParentElement(e) || domHost(domParentNode(e)) || null);
}"""
)

#: An element's explicit ARIA role: the first token of its ``role`` that
#: names a concrete role (``role="img button"`` is an ``img``; ``button``
#: only where every token before it names none), else null; as Playwright
#: reads it (``explicitRole(el)``: tokens split at spaces alone, so
#: ``"img\tbutton button"`` is a ``button``), and as the browser reads it
#: (``shownRole(el)``: split at any ASCII whitespace, a vertical tab too,
#: and in any case, as Blink splits it, so that one is an ``img``; every concrete role Chromium
#: knows, WAI-ARIA 1.3's, Graphics-ARIA's and DPUB-ARIA's too, so
#: ``role="graphics-symbol button"`` and ``role="image button"`` are
#: images; ``sectionheader`` and ``sectionfooter`` too, which Chromium 125
#: still reads past, where the walk takes the control around it).
_EXPLICIT_ROLE_JS = (
    "\n  const VALID_ROLES = new Set("
    + json.dumps(sorted(_ARIA_ROLES))
    + ");\n  const SHOWN_ROLES = new Set("
    + json.dumps(sorted(_SHOWN_ROLES))
    + """);
  const explicitRole = e => (domAttr(e, 'role') || '').split(' ').map(r => r.trim())
    .find(r => VALID_ROLES.has(r)) || null;
  const shownRole = e => (domAttr(e, 'role') || '').toLowerCase().split(/[ \\t\\n\\v\\f\\r]+/)
    .find(r => SHOWN_ROLES.has(r)) || null;
"""
)

#: An element's ARIA role as Playwright's ``getAriaRole`` reads it, by
#: the DOM's own getters (``ariaRole(el)``): the first valid token of its
#: ``role``, else the role HTML gives its tag (a ``<fieldset>``,
#: ``<details>`` or ``<optgroup>`` is a ``group``, an ``<a href>`` a
#: ``link``, a ``<tr>`` a ``row``, a ``<td>`` in a grid a ``gridcell``, an
#: ``<input>`` but a hidden one a form control's role, a ``<th>`` as the
#: Playwright installed here places it: :func:`_pw_places_headers`); ``none`` and
#: ``presentation`` read as the tag's role only on a focusable element or
#: one with a global ARIA attribute (``aria-disabled`` is none), and a
#: row, row group, cell or list item in a presentational table or list is
#: presentational too, as Playwright's getImplicitAriaRole has it.
#: ``ROLES``: the roles aria-disabled disables.
_ARIA_ROLE_JS = (
    """
  const ROLES = new Set(['application', 'button', 'composite', 'gridcell', 'group',
    'input', 'link', 'menuitem', 'scrollbar', 'separator', 'tab', 'checkbox',
    'columnheader', 'combobox', 'grid', 'listbox', 'menu', 'menubar', 'menuitemcheckbox',
    'menuitemradio', 'option', 'radio', 'radiogroup', 'row', 'rowheader', 'searchbox',
    'select', 'slider', 'spinbutton', 'switch', 'tablist', 'textbox', 'toolbar', 'tree',
    'treegrid', 'treeitem']);"""
    + _EXPLICIT_ROLE_JS
    + """
  const tableOf = e => {
    for (let n = e; n; n = domHost(Node.prototype.getRootNode.call(n))) {
      const table = Element.prototype.closest.call(n, 'table');
      if (table) return table;
    }
    return null;
  };
  const inGrid = e => {
    const table = tableOf(e);
    return !!table && /^(grid|treegrid)$/.test(explicitRole(table) || '');
  };
  // A header cell as the Playwright installed here reads it (HEADERS_PLACED:
  // 1.57 on): by its scope, else by where it sits (a lone one in a table of
  // one row has no role, one beside a data cell with content heads a row,
  // any other a column); before 1.57 by its scope ("col" or "row") alone,
  // else a cell, a gridcell in a grid.
  const next = domGet(Element, 'nextElementSibling');
  const prev = domGet(Element, 'previousElementSibling');
  const rowsOf = domGet(HTMLTableElement, 'rows');
  const textOf = domGet(Node, 'textContent');
  const childrenOf = domGet(Element, 'children');
  const headerCell = e => !!e && e.localName === 'th';
  const filledCell = e => !!e && e.localName === 'td'
    && (!!(textOf.call(e) || '').trim() || childrenOf.call(e).length > 0);
  const headerRole = e => {
    const scope = domAttr(e, 'scope');
    if (!HEADERS_PLACED) {
      if (scope === 'col') return 'columnheader';
      if (scope === 'row') return 'rowheader';
      return inGrid(e) ? 'gridcell' : 'cell';
    }
    if (scope === 'col' || scope === 'colgroup') return 'columnheader';
    if (scope === 'row' || scope === 'rowgroup') return 'rowheader';
    const after = next.call(e), before = prev.call(e);
    if (!after && !before) {
      const parent = domParentElement(e);
      if (parent && parent.localName === 'tr') {
        const table = tableOf(parent);
        if (table && rowsOf.call(table).length <= 1) return null;
      }
      return 'columnheader';
    }
    if (headerCell(after) && headerCell(before)) return 'columnheader';
    if (filledCell(after) || filledCell(before)) return 'rowheader';
    return 'columnheader';
  };
  const inputType = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'type').get;
  const IMPLICIT = {
    a: e => (domHasAttr(e, 'href') ? 'link' : null),
    area: e => (domHasAttr(e, 'href') ? 'link' : null),
    button: () => 'button', datalist: () => 'listbox', details: () => 'group',
    fieldset: () => 'group', hr: () => 'separator', optgroup: () => 'group',
    option: () => 'option', select: () => 'combobox', textarea: () => 'textbox',
    tr: () => 'row', td: e => (inGrid(e) ? 'gridcell' : 'cell'), th: headerRole,
    input: e => (String(inputType.call(e)).toLowerCase() === 'hidden' ? null : 'textbox'),
  };
  // Playwright's conflict resolution: a none or presentation role holds
  // unless the element is focusable (natively, never natively disabled,
  // or by a tabindex) or has a global ARIA attribute (aria-disabled is
  // none: ARIA 1.2 deprecates it as global).
  const LABEL_OFF = ['caption', 'code', 'deletion', 'emphasis', 'generic', 'insertion',
    'paragraph', 'presentation', 'strong', 'subscript', 'superscript'];
  const GLOBAL = [['aria-atomic'], ['aria-busy'], ['aria-controls'], ['aria-current'],
    ['aria-describedby'], ['aria-details'], ['aria-dropeffect'], ['aria-flowto'],
    ['aria-grabbed'], ['aria-hidden'], ['aria-keyshortcuts'], ['aria-label', LABEL_OFF],
    ['aria-labelledby', LABEL_OFF], ['aria-live'], ['aria-owns'], ['aria-relevant'],
    ['aria-roledescription', ['generic']]];
  const tagOf = e => (typeof e.tagName === 'string' ? e.tagName.toUpperCase()
    : e instanceof HTMLFormElement ? 'FORM' : '');
  // Natively disabled as the Playwright installed reads it (tag: the tag
  // name as it reads it): a button, input, select, textarea, option or
  // optgroup (no form-associated element) disabled itself or in a disabled
  // fieldset, any of its legends too before 1.52 (from 1.52 the nearest
  // one's first legend is not), an option in a disabled optgroup from 1.54.
  const nativelyDisabled = (e, tag) => {
    if (!['BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'OPTION', 'OPTGROUP'].includes(tag)) {
      return false;
    }
    const near = sel => Element.prototype.closest.call(e, sel);
    if (domHasAttr(e, 'disabled')) return true;
    if (PW.at154 && tag === 'OPTION' && near('optgroup[disabled]')) return true;
    if (PW.at152) {
      const set = near('fieldset[disabled]');
      const legend = set && Element.prototype.querySelector.call(set, ':scope > legend');
      return !!set && !(legend && Node.prototype.contains.call(legend, e));
    }
    for (let n = e; n; n = domParentElement(n)) {
      if (String(n.tagName).toUpperCase() === 'FIELDSET' && domHasAttr(n, 'disabled')) {
        return true;
      }
    }
    return false;
  };
  const hiddenOf = domGet(HTMLElement, 'hidden');
  const focusable = e => {
    const tag = tagOf(e);
    if (nativelyDisabled(e, !PW.at154 ? e.tagName : tag)) return false;
    if (['BUTTON', 'DETAILS', 'SELECT', 'TEXTAREA'].includes(tag)) return true;
    if (tag === 'A' || tag === 'AREA') return domHasAttr(e, 'href');
    if (tag === 'INPUT') return !hiddenOf.call(e);
    return !Number.isNaN(Number(String(domAttr(e, 'tabindex'))));
  };
  const keepsRole = (e, role) => focusable(e)
    || GLOBAL.some(([a, off]) => !(off && off.includes(role || '')) && domHasAttr(e, a));
  // A table's rows, row groups and cells, a list's items, a dl's terms and
  // definitions take a none or presentation role their owner holds, as
  // Playwright's getImplicitAriaRole has it: <tr aria-disabled="true"> in
  // <table role="presentation"> is presentational, aria-disabled and all.
  const INHERITS = {DD: ['DL', 'DIV'], DIV: ['DL'], DT: ['DL', 'DIV'], LI: ['OL', 'UL'],
    TBODY: ['TABLE'], TD: ['TR'], TFOOT: ['TABLE'], TH: ['TR'], THEAD: ['TABLE'],
    TR: ['THEAD', 'TBODY', 'TFOOT', 'TABLE']};
  const implicitRole = e => {
    const role = Object.prototype.hasOwnProperty.call(IMPLICIT, e.localName)
      ? IMPLICIT[e.localName](e) : null;
    if (!role) return null;
    for (let n = e; n;) {
      const parent = domParentElement(n) || domHost(domParentNode(n)) || null;
      const owners = INHERITS[tagOf(n)];
      if (!owners || !parent || !owners.includes(tagOf(parent))) break;
      const held = explicitRole(parent);
      if ((held === 'none' || held === 'presentation') && !keepsRole(parent, held)) {
        return held;
      }
      n = parent;
    }
    return role;
  };
  const ariaRole = e => {
    const own = explicitRole(e);
    if (!own) return implicitRole(e);
    if (own === 'none' || own === 'presentation') {
      const implicit = implicitRole(e);
      if (keepsRole(e, implicit)) return implicit;
    }
    return own;
  };
"""
)

#: Whether Playwright takes a control as enabled, read by the DOM's own
#: getters: not natively disabled and no aria-disabled "true" as the Playwright
#: installed here reads it (:data:`_UP_JS`'s ``domAriaDisabled``) up its
#: DOM parents and shadow hosts, nearest first: from 1.52 on, only for a
#: control of a role aria-disabled disables (:data:`_ARIA_ROLE_JS`: a
#: button, a link, a form control, a fieldset, or an explicit role such as
#: ``group``), on it or on any element above it; before 1.52, on it or any
#: element above it of such a role, whatever its own (a ``<span>`` in a
#: ``<fieldset aria-disabled="true">`` is disabled there:
#: :func:`_pw_reads_aria_disabled_up`). Asked, as Playwright asks it, of
#: the element it reads for the one given (``retarget``): the button,
#: ``[role=button]``, checkbox or radio a node is in, a label's control
#: (``<label for="b">`` of a ``<button id="b" disabled>`` is disabled),
#: each rule as the Playwright installed has it
#: (:data:`_PW_ENABLED_RULES`), natively disabled too: a disabled
#: fieldset's first legend disables before 1.52, a disabled optgroup only
#: from 1.54, a disabled form-associated element never, just as
#: ``locator.is_enabled()`` answers. What a click waits for; the press
#: itself asks more (:data:`_PRESSABLE_JS`, :data:`_HIT_PRESSABLE_JS`:
#: ``:disabled``, as the browser lands it).
_ENABLED_JS = (
    "node => {"
    + _UP_JS
    + f"""
  const HEADERS_PLACED = {json.dumps(_PW_PLACES_HEADERS)};
  const ROLE_FIRST = {json.dumps(_PW_READS_ARIA_DISABLED_UP)};
  const PW = {json.dumps(_PW_ENABLED_RULES)};"""
    + _ARIA_ROLE_JS
    + """
  const closest = (e, sel) => Element.prototype.closest.call(e, sel);
  const editable = domGet(HTMLElement, 'isContentEditable');
  const control = domGet(HTMLLabelElement, 'control');
  const typed = e => domMatches(e, 'input, textarea, select')
    || (e instanceof HTMLElement && editable.call(e));
  let el = node;
  if (!typed(el)) el = closest(el, 'button, [role=button], [role=checkbox], [role=radio]') || el;
  const OWN = PW.at165
    ? 'a, input, textarea, button, select, option, optgroup, [role=link], [role=button], [role=checkbox], [role=radio]'
    : PW.at146
      ? 'a, input, textarea, button, select, [role=link], [role=button], [role=checkbox], [role=radio]'
      : 'input, textarea, button, select, [role=button], [role=checkbox], [role=radio]';
  if (!domMatches(el, OWN) && !(el instanceof HTMLElement && editable.call(el))) {
    const label = closest(el, 'label');
    if (PW.at150) {
      if (label && control.call(label)) el = control.call(label);
    } else if (label) {
      el = label;
    }
  }
  if (!PW.at150 && el instanceof HTMLLabelElement) el = control.call(el) || el;
  // Whatever it reads, the press asks :disabled itself (_HIT_PRESSABLE_JS).
  if (nativelyDisabled(el, !PW.at154 ? el.tagName : tagOf(el))) return false;
  if (ROLE_FIRST && !ROLES.has(ariaRole(el) || '')) return true;
  for (let e = el; e; e = domParentElement(e) || domHost(domParentNode(e)) || null) {
    const own = ROLE_FIRST || ROLES.has(ariaRole(e) || '') ? domAriaDisabled(e) : null;
    if (own !== null) return !own;
  }
  return true;
}"""
)

#: Whether a control paints: visible, and at an opacity above 0, as is
#: every box it renders in (through the slot it renders in and across
#: shadow hosts; checkVisibility also through a slot in a closed shadow
#: root, out of reach of the walk), none of them filtered to nothing (an
#: opacity(0) filter hides a box at opacity 1; a url() filter may too).
_PAINTED_JS = (
    "el => {"
    + _UP_JS
    + _FILTER_HIDES_JS
    + r"""
  const own = getComputedStyle(el);
  if (own.visibility !== 'visible') return false;
  if (own.display !== 'contents' && el.checkVisibility
      && !el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) {
    return false;
  }
  for (let e = el; e; e = domFlatUp(e)) {
    const s = getComputedStyle(e);
    if (s.display !== 'contents' && parseFloat(s.opacity) <= 0) return false;
    if (filterHides(s.filter)) return false;
  }
  return true;
}"""
)

#: A point in the viewport off the element (the corners first, then beside
#: it), where the pointer can rest before coming onto it again; null for
#: none.
_OFF_POINT_JS = (
    "el => {"
    + _UP_JS
    + """
  const r = el.getBoundingClientRect(), w = innerWidth, h = innerHeight;
  const cx = (r.left + r.right) / 2, cy = (r.top + r.bottom) / 2;
  const on = (x, y) => {
    let hit = document.elementFromPoint(x, y);
    while (hit && hit.shadowRoot) {
      const inner = hit.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === hit) break;
      hit = inner;
    }
    for (let e = hit; e; e = domFlatUp(e)) {
      if (e === el) return true;
    }
    return false;
  };
  for (const [x, y] of [[0, 0], [w - 1, 0], [0, h - 1], [w - 1, h - 1],
       [r.left - 2, cy], [r.right + 2, cy], [cx, r.top - 2], [cx, r.bottom + 2]]) {
    if (x >= 0 && y >= 0 && x < w && y < h && !on(x, y)) return [x, y];
  }
  return null;
}"""
)

#: Run through DevTools on the element DevTools hit at ``(x, y)`` in its
#: document (``this``), before the pointer comes: when it is inside a
#: closed shadow root, leaves on its document (:data:`_HELD_HIT_KEY`) a
#: check, for the last look, that it is still on the page, still the
#: element found at that point down through each shadow root around it
#: (the closed ones it is in held here, which the page's scripts cannot
#: reach), and the control it is in still reads as it read (a button whose
#: "Open" turns "Preview" in place); true when one is left. The check
#: returns a boolean alone: nothing in a closed root is handed to the
#: page's scripts. ``roots`` are every closed shadow root DevTools found on
#: the page: the walk up from the hit takes the slot a node renders in
#: inside one too (where ``assignedSlot`` is null to every script), and a
#: hit slotted into one is held as a hit in one is.
_HOLD_HIT_JS = (
    "function(x, y, ...closedRoots) {"
    + _UP_JS
    + _EXPLICIT_ROLE_JS
    + """
  const hit = this;
  const doc = Object.getOwnPropertyDescriptor(Node.prototype, 'ownerDocument').get.call(hit);
  const rootOf = n => Node.prototype.getRootNode.call(n);
  const mode = Object.getOwnPropertyDescriptor(ShadowRoot.prototype, 'mode').get;
  const roots = new Map();
  for (const r of closedRoots) {
    const h = domHost(r);
    if (h) roots.set(h, r);
  }
  const slots = DocumentFragment.prototype.querySelectorAll;
  const assigned = HTMLSlotElement.prototype.assignedNodes;
  // Up the flat tree: the slot a node renders in, in a closed root too
  // (an <x-icon>'s closed root slotting <span>+</span> into <button
  // aria-label="Open">), else up as domFlatUp goes.
  const flatUp = n => {
    const slot = domSlot(n);
    if (slot) return slot;
    const p = domParentNode(n), r = p && roots.get(p);
    if (r && mode.call(r) === 'closed') {
      for (const s of slots.call(r, 'slot')) {
        if (assigned.call(s).includes(n)) return s;
      }
    }
    return domFlatUp(n);
  };
  let closed = false;
  for (let e = hit; e && !closed; e = flatUp(e)) {
    const r = rootOf(e);
    closed = domNodeType(r) === 11 && mode.call(r) === 'closed';
  }
  for (let r = rootOf(hit); r && domNodeType(r) === 11; r = rootOf(domHost(r))) {
    roots.set(domHost(r), r);
  }
  if (!closed) {
    doc[Symbol.for('"""
    + _HELD_HIT_KEY
    + """')] = null;
    return false;
  }
  const at = () => {
    let e = doc.elementFromPoint(x, y);
    while (e) {
      const r = domShadowRoot(e) || roots.get(e);
      const inner = r ? r.elementFromPoint(x, y) : null;
      if (!inner || inner === e) break;
      e = inner;
    }
    return e;
  };
  const inner = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'innerText').get;
  const text = Object.getOwnPropertyDescriptor(Node.prototype, 'textContent').get;
  const style = getComputedStyle;
  // The control the hit is in: the nearest interactive one up the flat
  // tree from it, through the slot it renders in and across the shadow
  // roots it is in (a <span> in an <x-icon>'s open root in a button is the
  // button's, and so is a <span> slotted into an <x-icon> whose open root
  // holds <button><slot></slot></button>): a native control, a link, or an element
  // whose role, its first valid token as the browser reads it, is
  // interactive; never a role="img", "presentation", "none", "generic" or
  // "text" inside one: a <span role="img"> in <button aria-label="Open">
  // is the button's, and so is a <span role="img button"> or <span
  // role="img&#9;button button">, an img (its "button" is a fallback
  // never taken).
  const INTERACTIVE = new Set("""
    + json.dumps(sorted(_INTERACTIVE_ROLES))
    + """);
  // A <summary> only as the first summary child of its <details>, the
  // disclosure (a "+" <summary> over <button aria-label="One"> is the
  // button's).
  const mainSummary = e => {
    const p = domParentNode(e);
    return !!p && domNodeType(p) === 1 && domMatches(p, 'details')
      && Element.prototype.querySelector.call(p, ':scope > summary') === e;
  };
  const control = () => {
    for (let e = hit; e && domNodeType(e) === 1; e = flatUp(e)) {
      if (domMatches(e, 'button, a[href], input, select, textarea')
          || (domMatches(e, 'summary') && mainSummary(e))
          || INTERACTIVE.has(shownRole(e))) {
        return e;
      }
    }
    return hit;
  };
  // An element's whole label as aimed at, it and every element in it,
  // through the shadow roots in it (closed ones DevTools found too) and
  // what its slots take (an <img alt> in an <x-icon>'s open root in the
  // button is the button's label too): its text, the ::before and ::after
  // text (no innerText holds it: a button whose ::before "Open" turns
  // "Preview" reads "" both times) with all it draws from (its quotes, its
  // counters and the element's, and each attribute its attr() names: an
  // open-quote whose quotes "Open" "End" turn "Preview" "End" keeps its
  // content), each one's own text, aria-label, title, alt and value, and
  // the whole label of each element its aria-labelledby or
  // aria-describedby names (split at ASCII whitespace alone, as IDREFs
  // are: an id holding a no-break space is one), looked up in the root of
  // the element that names it (a slotted <span aria-labelledby="lbl">
  // names the "lbl" beside it, never one in the button's root; that one's
  // own aria-label, alt, generated text and text too), each element its
  // ariaLabelledByElements or ariaDescribedByElements holds, and each
  // <label> of it (a <label for> beside a blank button), each read once:
  // an <img alt> in the button, or the aria-label of the element that
  // labels it, turned "Preview" is another label. Chromium's own name and
  // description of the control are held besides (_hit_held).
  const ATTRS = ['aria-label', 'title', 'alt', 'aria-labelledby', 'aria-describedby'];
  const kids = domGet(Node, 'childNodes');
  const nodeText = domGet(Node, 'nodeValue');
  const whole = c => {
    const got = [], texts = [], met = new Set();
    const walk = n => {
      if (met.has(n)) return;
      met.add(n);
      if (domNodeType(n) === 3) {
        texts.push(nodeText.call(n));
        return;
      }
      if (domNodeType(n) === 1) got.push(n);
      const shadow = domShadowRoot(n) || (domNodeType(n) === 1 ? roots.get(n) : null);
      if (shadow) walk(shadow);
      if (domNodeType(n) === 1 && n.localName === 'slot') {
        for (const a of assigned.call(n, {flatten: true})) walk(a);
      }
      for (const k of kids.call(n)) walk(k);
    };
    walk(c);
    return [got, texts];
  };
  const COUNTERS = ['counterReset', 'counterIncrement', 'counterSet'];
  const drawn = (e, which) => {
    const s = style(e, which), c = s.content;
    return [c, s.quotes, ...COUNTERS.map(k => s[k]),
      [...c.matchAll(/\\battr\\(\\s*([-\\w]+)/gi)].map(m => domAttr(e, m[1]))];
  };
  const label = (c, seen) => {
    if (seen.has(c)) return null;
    seen.add(c);
    const [own, texts] = whole(c);
    return [c instanceof HTMLElement ? inner.call(c) : text.call(c), text.call(c), texts,
      own.map(e => [drawn(e, '::before'), drawn(e, '::after'),
        ...COUNTERS.map(k => style(e)[k]),
        ...ATTRS.map(a => domAttr(e, a)), typeof e.value === 'string' ? e.value : null,
        ...['aria-labelledby', 'aria-describedby'].map(a => (domAttr(e, a) || '')
          .split(/[\\t\\n\\f\\r ]+/).filter(Boolean).map(id => {
            const root = rootOf(e);
            const n = root.getElementById ? root.getElementById(id) : null;
            return n ? label(n, seen) : null;
          })),
        ...['ariaLabelledByElements', 'ariaDescribedByElements', 'labels']
          .map(k => [...(e[k] || [])].map(n => label(n, seen)))])];
  };
  const said = () => {
    const c = control();
    return JSON.stringify([c === hit, label(c, new Set())]);
  };
  // Held as the very control, the same object, not one that reads alike:
  // a button replaced by its clone holding the same <span>+</span> and
  // "Open" is another button.
  const connected = Object.getOwnPropertyDescriptor(Node.prototype, 'isConnected').get;
  const found = at(), held = said(), aimed = control();
  doc[Symbol.for('"""
    + _HELD_HIT_KEY
    + """')] = (px, py) => px === x && py === y && connected.call(hit)
    && connected.call(found) && at() === found && control() === aimed && said() === held;
  return true;
}"""
)

#: The last look before a press, its checks all in one task (only what
#: each File taken there holds is read after it, then, in the task that
#: ends the look, all of it read again, each File the very File taken:
#: any of it changed while the Files were read reads :data:`_MOVED`), nothing
#: asked of the browser between it and the button going down but whether
#: DevTools pushed a shadow root meanwhile, and the press itself:
#: whether control ``el`` is still as aimed (``aim``, :data:`_STILL_HIT_JS`:
#: the same element hit at the point, the same chain up to it, the frames
#: where they were), painted (:data:`_PAINTED_JS`) and taking a press, as
#: does the element hit and each up from it (:data:`_PRESSABLE_JS`,
#: :data:`_HIT_PRESSABLE_JS`), with ``held`` the element DevTools hit in a
#: closed shadow root still the one hit there (:data:`_HOLD_HIT_JS`), list
#: ``row``'s text as rendered (null with
#: no row), and the text of each shown match of identity header ``sel``
#: (null with none; :data:`_NOT_CSS` for one no task can match), and,
#: with ``whole``, what ``row`` is (:data:`_ROW_IDENTITY_JS`, ``[identity,
#: forms]``, ``heard`` as a look takes it): a button that comes over the
#: row, a header that turns, or a row's link or form that turns, while any
#: other check ran, is seen here, in the same task as the target.
#: :data:`_UNREADABLE` in place of text that cannot be read.
_LAST_LOOK_JS = (
    "async (el, [aim, row, sel, heard, whole, held]) => {"
    + _LOOK_JS
    + "\n  const LATER = false;"
    + _ROW_IDENTITY_JS
    + "\n  const stillHit = "
    + _STILL_HIT_JS
    + ";\n  const painted = "
    + _PAINTED_JS
    + ";\n  const pressable = "
    + _PRESSABLE_JS
    + ";\n  const hitPressable = "
    + _HIT_PRESSABLE_JS
    + """;
  const read = n => {
    try {
      return renderedText(n);
    } catch (e) {
      if (e instanceof Unreadable) return 'openadapt:unreadable';
      throw e;
    }
  };
  const holds = el.ownerDocument[Symbol.for('"""
    + _HELD_HIT_KEY
    + """')];
  const look = () => {
    const ok = stillHit(el, aim) && painted(el) && pressable(el)
      && hitPressable(aim[0], row || el)
      && (!held || (typeof holds === 'function' && holds(aim[3], aim[4]) === true));
    let header = null;
    if (sel !== null) {
      try {
        header = shownMatching(sel).map(read);
      } catch (e) {
        if (e instanceof Unreadable) header = 'openadapt:unreadable';
        else header = 'openadapt:not-css';
      }
    }
    const text = row ? read(row) : null;
    let now = null;
    if (whole && row) {
      try {
        now = [identity(row), forms];
      } catch (e) {
        now = 'openadapt:unreadable';
      }
    }
    return [ok, text, header, now];
  };
  // All of it as one task reads it, a form-associated payload built again
  // (stopped at the window: no page listener runs), and each File taken,
  // from a file input or a payload, by itself.
  const said = got => JSON.stringify(got);
  const taken = () => pending.map(p => p[0]);
  let [ok, text, header, now] = look();
  // Only what each File taken there holds is read after it (readFiles);
  // then, in the task that ends the look, all of it is read again, File
  // by File as the same File: a File put in another's place (in a file
  // input, or set through ElementInternals), a hidden field turned, or a
  // header, a row's text or the target changed while the Files were
  // read, is another row.
  if (Array.isArray(now)) {
    const first = said([ok, text, header, now]), files = taken();
    try {
      await readFiles();
      now = JSON.parse(JSON.stringify(now));
      // Nothing a read keeps (texts Playwright's engine matched, boxes
      // found reflected, forms and Files taken) is kept for the read again.
      pending.length = 0;
      forms.length = 0;
      formAt.clear();
      pqTexts.clear();
      reflected.clear();
      const again = look();
      const still = taken();
      if (said(again) !== first || still.length !== files.length
          || still.some((v, i) => v !== files[i])) {
        now = 'openadapt:moved';
      }
    } catch (e) {
      now = 'openadapt:unreadable';
    }
  }
  return [ok, text, header, now];
}"""
)


def _row_identity(identity: Any, forms: Any) -> str:
    """What a list row is (:data:`_ROW_IDENTITY_JS`'s ``identity(row)``)
    as one string: each form it names by place in ``forms`` written out
    once, in the order the row first names it, and named by that order
    in its place: the same row read in a look at the whole list and alone
    in the last look before its press compare equal, and a row of 400
    controls of one form writes that form once, not 400 times."""
    used: dict[int, int] = {}
    said = [
        [
            name,
            [
                [k, used.setdefault(v, len(used)) if k == ".form" else v]
                for k, v in attrs
            ],
        ]
        for name, attrs in identity
    ]
    return json.dumps([[forms[v] for v in used], said])


class _PlaywrightPager:
    def __init__(self, kernel: PlaywrightAnchorKernel, **anchors: Any) -> None:
        self.k = kernel
        self.a = anchors
        #: Where the pointer was brought onto Copy, and onto Next: they are
        #: pressed there, the pointer never moved onto them again, and only
        #: while it still rests there (:attr:`PlaywrightAnchorKernel.pointer_at`).
        self._copy_point: tuple[float, float] | None = None
        self._next_point: tuple[float, float] | None = None
        #: What the list row about to be pressed is (:func:`_row_identity`),
        #: from the look :meth:`open_item` presses it off.
        self._pressing: str | None = None

    def _look(self, anchor_id: str, *, pick: bool | str) -> Any:
        """:data:`_SHOWN_JS` for an anchor, on the authorized origin."""
        k = self.k
        selector = k.catalog.spec(anchor_id).selector
        k.require_origin()
        left = k._left_origin
        run = k.page.evaluate_handle if pick is True else k.page.evaluate

        def marked(got: Any, marker: str) -> bool:
            if pick is True:
                return got.as_element() is None and got.json_value() == marker
            return bool(got == marker)

        k._mark_closed_hidden()
        got = run(_SHOWN_JS, [selector, None, pick])
        try:
            if marked(got, _NOT_CSS):
                # A selector only Playwright parses, or orders its own way:
                # the elements it finds now, in its order, each still checked
                # for being shown in the task that reads it, the page watched
                # from before that query: any change between them (a box
                # checked by script) is no account of it.
                _let_go([got])
                got = None
                _refuse_unported(selector)
                with _watched(k.page) as made:
                    made.extend(k.page.query_selector_all(selector))
                    found = [k._bind(h, left) for h in made]
                    got = run(_SHOWN_JS, [selector, found, pick])
            k._still_home(left)
            if marked(got, _MOVED):
                raise Escalation("STALE_PAGE", "the page changed while it was read")
            if marked(got, _UNREADABLE):
                raise Escalation(
                    "STALE_PAGE", "the page shows text that cannot be read"
                )
        except BaseException:
            _let_go([got])
            raise
        return got

    def _visible(self, anchor_id: str) -> list[tuple[str, bool]]:
        """``(text, enabled)`` of each shown element of the anchor.

        An element kept attached but hidden is never one of them. The text
        is what the element renders (:data:`_LOOK_JS`), so text at opacity
        0 is never part of it.
        """
        return [
            (" ".join(str(text).split()), bool(enabled))
            for text, enabled in self._look(anchor_id, pick=False)
        ]

    def _shown_element(self, anchor_id: str) -> Any:
        """The anchor's first shown element, origin-checked, or None; the
        caller lets go of it (:func:`_let_go`)."""
        got = self._look(anchor_id, pick=True)
        element = got.as_element()
        try:
            if element is None:
                return None
            return self.k._bind(element, self.k._left_origin)
        except BaseException:
            _let_go([got])
            raise
        finally:
            if element is None:
                _let_go([got])

    def _text(self, anchor_id: str) -> str:
        shown = self._visible(anchor_id)
        return shown[0][0] if shown else ""

    def _shown(self, anchor_id: str) -> bool:
        """Whether an element of the anchor shows (:data:`_LOOK_JS`), its
        text never read: a row whose ``::before`` shows a counter is on
        screen, for ``max_pages=0`` to halt on, not unreadable, matches in
        two trees alike."""
        return self._look(anchor_id, pick="any") is True

    @staticmethod
    def _one_identity(texts: Sequence[str]) -> str:
        """The identity header shown, '' for none.

        Two headers shown with different text are two records: neither is
        taken (``WRONG_RECORD``).
        """
        shown = {" ".join(str(t).split()) for t in texts}
        if len(shown) > 1:
            raise Escalation("WRONG_RECORD", "two identity headers are shown")
        return shown.pop() if shown else ""

    def _identity_of(self, anchor_id: str) -> str:
        return self._one_identity([text for text, _on in self._visible(anchor_id)])

    def identity_text(self) -> str:
        return self._identity_of(self.a["identity_anchor"])

    def empty_shown(self) -> bool:
        empty = self.a.get("empty_anchor")
        return bool(empty) and self._shown(empty)

    def is_empty(self) -> bool:
        return self.empty_shown() or not self.has_item()

    def has_item(self) -> bool:
        return self._shown(self.a["item_anchor"])

    def empty_without_items(self) -> bool:
        """Whether the empty marker shows and no item does, both matched and
        read in one task (:data:`_EMPTY_ALONE_JS`): a row gone between two
        looks never reads as an empty list. A selector only Playwright
        parses is matched in that task too (:data:`_PW_QUERY_JS`); one no
        task can match halts ``STALE_PAGE``, never found by Playwright
        queries apart from it, which the page could change between, unseen.
        A marker is held to the engines whose asks of text are read there
        as shown (:data:`_MARKER_ENGINES`): any other (``xpath=``,
        ``role=``, ``internal:has``) could vouch for hidden text, and halts
        ``STALE_PAGE`` too."""
        empty = self.a.get("empty_anchor")
        if not empty:
            return False
        k = self.k
        raws = [k.catalog.spec(a).selector for a in (empty, self.a["item_anchor"])]
        parts = _selector_parts(raws[0])
        if any(
            capture or name not in _MARKER_ENGINES for name, _b, _s, capture in parts
        ):
            raise Escalation("STALE_PAGE", "the empty marker cannot be read as shown")
        sels = [_visible_bare(raw) for raw in raws]
        # A marker that ended ">> visible=true" is held to Playwright's own
        # visible=true there (its box of some size); a row is any shown.
        strict = [sels[0] != raws[0], False]
        k.require_origin()
        left = k._left_origin
        k._mark_closed_hidden()
        looks = [
            [sel, _text_engine(sel), tight, _text_chain(sel)]
            for sel, tight in zip(sels, strict, strict=True)
        ]
        got = k.page.evaluate(_EMPTY_ALONE_JS, [*looks, _css_marker_branches(sels[0])])
        k._still_home(left)
        if got == _NOT_CSS:
            raise Escalation("STALE_PAGE", "the list cannot be read in one look")
        if got == _UNREADABLE:
            raise Escalation("STALE_PAGE", "the page shows text that cannot be read")
        return got is True

    def page_digest(self) -> str:
        """Digest of the item as shown, its copy controls' labels included.

        From :data:`_PAGE_JS`, so the pointer showing or hiding a hover-only
        copy control leaves it unchanged (:func:`_same_page`), while another
        item taking the screen (its copy label, an input's value or
        aria-label, the label it renders, or another copy control shown in
        its place) does not. Each field and the body count too, set apart
        from the item or not: a scroll that turns only a status shown beside
        the item ("In Error" to "Final") brings up another page. A
        selector only Playwright parses is matched in the same task
        (:data:`_PW_QUERY_JS`); one no task can match halts ``STALE_PAGE``:
        texts read in separate looks could be two pages'.
        """
        k = self.k
        copy = self.a.get("copy_anchor")
        anchors = [*self.a.get("fields", {}).values()]
        if self.a.get("body_anchor"):
            anchors.append(self.a["body_anchor"])
        k.require_origin()
        left = k._left_origin
        k._mark_closed_hidden()
        got = k.page.evaluate(
            _PAGE_JS,
            [
                k.catalog.spec(self.a["item_anchor"]).selector,
                k.catalog.spec(copy).selector if copy else None,
                [k.catalog.spec(a).selector for a in anchors],
            ],
        )
        k._still_home(left)
        if got == _UNREADABLE:
            # A copy control whose label cannot be read is never left out.
            raise Escalation("STALE_PAGE", "the page shows text that cannot be read")
        if got is None:
            raise Escalation("STALE_PAGE", "the page cannot be read in one look")
        text, labels, showing, texts = got
        material = canonical_json(
            {
                "item": " ".join(str(text).split()),
                "copy": list(labels),
                "fields": [" ".join(str(t).split()) for t in texts],
            }
        )
        stable = hashlib.sha256(material.encode("utf-8")).hexdigest()
        shown = (
            hashlib.sha256(canonical_json(list(showing)).encode("utf-8")).hexdigest()
            if showing
            else ""
        )
        return page_digest_of(stable, shown)

    def read_fields(self) -> dict[str, str]:
        """Each field's text as shown (:meth:`_text`), all found and read in
        one task (:data:`_FIELDS_JS`): fields from two renders (a title read
        off one item, its status off the next) are never one item's. A
        selector only Playwright parses is matched in that task too, as
        Playwright matches it (:data:`_PW_QUERY_JS`); one no task can match
        (``role=``, ``xpath=``) halts ``STALE_PAGE``, never found by
        Playwright queries apart from the read, which the page could change
        between, by any means, unseen."""
        return self._fields_with(None)[1]

    def _fields_with(self, identity: str | None) -> tuple[str, dict[str, str]]:
        """The identity header anchor ``identity`` shows ('' for none or no
        anchor) and each field's text, all found and read in the one task
        of :meth:`read_fields`: a header read in another task could be
        another record's, its fields this one's."""
        k = self.k
        names = list(self.a["fields"])
        sels = [k.catalog.spec(a).selector for a in self.a["fields"].values()]
        every = [False] * len(sels)
        if identity is not None:
            sels.append(k.catalog.spec(identity).selector)
            every.append(True)
        k.require_origin()
        left = k._left_origin
        k._mark_closed_hidden()
        got = k.page.evaluate(_FIELDS_JS, [sels, every])
        k._still_home(left)
        if got == _NOT_CSS:
            raise Escalation("STALE_PAGE", "the fields cannot be read in one look")
        if got == _UNREADABLE:
            raise Escalation("STALE_PAGE", "the page shows text that cannot be read")
        header = self._one_identity(got.pop()) if identity is not None else ""
        return header, {
            name: " ".join(str(text).split())
            for name, text in zip(names, got, strict=True)
        }

    def visible_body(self) -> str:
        # The body as it is shown: a copy holding hidden text does not match.
        return self._text(self.a["body_anchor"])

    def read_page_snapshot(self) -> tuple[str, dict[str, str], str, str, str]:
        """Identity, fields, body and item text, all found and read in one
        ``evaluate``: one moment, of what is shown at that moment.

        Every selector is matched in that one task. A selector CSS cannot
        parse halts ``STALE_PAGE``: elements Playwright found in other calls
        could belong to two items.
        """
        k = self.k
        names = list(self.a["fields"])

        def selector(anchor_id: str) -> str:
            return k.catalog.spec(anchor_id).selector

        anchors = [selector(a) for a in self.a["fields"].values()]
        k.require_origin()
        left = k._left_origin
        k._mark_closed_hidden()
        read = k.page.evaluate(
            _SNAPSHOT_JS,
            [
                selector(self.a["identity_anchor"]),
                anchors,
                selector(self.a["body_anchor"]),
                selector(self.a["item_anchor"]),
                selector(self.a["copy_anchor"]),
            ],
        )
        k._still_home(left)
        if read is None:
            raise Escalation("STALE_PAGE", "the page could not be read in one look")
        identities, texts, body, item_text = read
        identity = self._one_identity(identities)
        texts = [" ".join(str(t).split()) for t in texts]
        body = " ".join(str(body).split())
        item_text = " ".join(str(item_text).split())
        fields = dict(zip(names, texts, strict=True))
        digest = item_digest_of(fields, body, item_text)
        return identity, fields, body, digest, item_text

    def _point_at(self, anchor_id: str) -> tuple[float, float]:
        """Bring the pointer onto the anchor's first shown element where it
        is hit (:meth:`PlaywrightAnchorKernel._aim`), pressing nothing; the
        point it rests on. One under another element is never pointed at."""
        k = self.k
        handle = self._shown_element(anchor_id)
        if handle is None:
            raise Escalation("STALE_PAGE", "the control is not on screen")
        at = None
        try:
            handle.scroll_into_view_if_needed(timeout=k.timeout_ms)
            at = k._aim(handle)
            aimed = k._lock_on(handle, at)
            # Disabled before the pointer comes: never hovered (a hover could
            # clear it).
            if not aimed[2].evaluate(_HIT_PRESSABLE_JS, handle):
                raise Escalation("STALE_PAGE", "the control does not take a press")
            point = aimed[4], aimed[5]
            # The aim held before goes as the pointer leaves it.
            k._pointer_moved()
            with k._gone_is_stale():
                k.page.mouse.move(*point)
            k._rest_at(point, aimed)
            at = None
            return point
        finally:
            _let_go([handle])
            _let_go_aim(at)

    def _takes_press_unhovered(self, anchor_id: str) -> bool:
        """Whether the anchor's first shown element, the pointer not on it,
        takes a press where it is hit (a disabled button in it does not),
        painted and taking a press as DevTools has it there too, through a
        closed shadow root's aria-disabled box around its slot
        (:meth:`PlaywrightAnchorKernel._lock_on`); with no point of it in
        view (scrolled away, covered), whether it and every element in it
        do (:data:`_ALL_PRESSABLE_JS`), as a hover that scrolls it into view
        may bring the pointer onto any of them. True when none shows. Asked
        before the pointer is brought near it."""
        k = self.k
        handle = self._shown_element(anchor_id)
        if handle is None:
            return True
        at = None
        try:
            try:
                at = k._aim(handle)
            except Escalation:
                return bool(handle.evaluate(_ALL_PRESSABLE_JS))
            try:
                k._lock_on(handle, at)
            except Escalation:
                return False
            return bool(
                handle.evaluate(_PRESSABLE_JS)
                and at[2].evaluate(_HIT_PRESSABLE_JS, handle)
            )
        finally:
            _let_go([handle])
            _let_go_aim(at)

    def _still_under(
        self, anchor_id: str, point: tuple[float, float], disabled: str = "STALE_PAGE"
    ) -> None:
        """Whether the anchor's first shown element is still where the
        pointer rests on it and still takes a press, its handle let go once
        asked; ``STALE_PAGE`` when it moved, went,
        faded to nothing, or another element is hit there than before the
        pointer came (:data:`_STILL_HIT_JS`), or the pointer was moved off
        it (a dialog answered), and ``disabled`` when it no longer takes a
        press."""
        if self.k.pointer_at != point:
            raise Escalation("STALE_PAGE", "the pointer was moved off the control")
        handle = None
        with self.k._gone_is_stale():
            try:
                handle = self._shown_element(anchor_id)
                hit = self.k.pointer_hit[2]
                if handle is None or not self.k._still_aimed(
                    handle, self.k.pointer_hit
                ):
                    raise Escalation(
                        "STALE_PAGE", "the control is no longer where the pointer rests"
                    )
                # aria-disabled is read up the DOM parents, as Playwright
                # takes it, and up the slot a control renders in
                # (_PRESSABLE_JS); so is the element hit.
                if not handle.evaluate(_PRESSABLE_JS) or not hit.evaluate(
                    _HIT_PRESSABLE_JS, handle
                ):
                    raise Escalation(disabled, "the control does not take a press")
            finally:
                _let_go([handle])
                # Read, DevTools rests before the press or move after it.
                self.k._dom_rest()

    def _press_in_place(
        self, anchor_id: str, point: tuple[float, float], disabled: str = "STALE_PAGE"
    ) -> None:
        """Press where the pointer rests, on the anchor, without moving it:
        moving it away and back would bring it onto the control again,
        unchecked. The write is counted, and watched, from the press itself,
        once the last check passed."""
        k = self.k
        self._still_under(anchor_id, point, disabled)
        if k.catalog.spec(anchor_id).commits:
            k._count_commit()
            k._arm_commit_watch()
        k.page.mouse.down()
        k.page.mouse.up()

    def copy_body(self, sentinel: str) -> str:
        page = self.k.page
        page.evaluate("s => navigator.clipboard.writeText(s)", sentinel)
        timeout = self.k.timeout_ms
        anchor = self.a["copy_anchor"]
        point, self._copy_point = self._copy_point, None

        def check() -> None:
            # Copy must still be where :meth:`point_at_copy` left the
            # pointer, enabled, the pointer still on it once any dialog is
            # answered: checked before the write fence counts a commit.
            if point is not None:
                self._still_under(anchor, point)

        def click() -> None:
            if point is not None:
                self._press_in_place(anchor, point)
            else:
                self.k._act(anchor, lambda h: h.click(timeout=timeout))

        # The copy control goes through the same write fence as any other
        # control the catalog marks as committing.
        self.k._step(
            click,
            settle=True,
            anchor_id=anchor,
            check=check,
            count_at_press=point is not None,
        )
        return str(page.evaluate("() => navigator.clipboard.readText()"))

    def point_at_body(self) -> None:
        """Bring the pointer onto the body shown, pressing nothing: a copy
        control shown only while the pointer is over the note shows. Nothing
        when no body shows (a note marked in error may have none), and none
        when a Copy shown does not take a press before the pointer comes
        (:meth:`_takes_press_unhovered`): the hover could enter it there and
        clear it. The item is skipped either way, never copied; a hover-only
        label left unseen leaves two such items alike, which halts as a page
        already read."""
        handle = self._shown_element(self.a["body_anchor"])
        copy = self.a.get("copy_anchor")
        if handle is None:
            return

        def enter() -> None:
            # Off the body first: what that move brings up (a disabled
            # button over the body) is what the point is checked against.
            self._leave(handle)
            if copy and not self._takes_press_unhovered(copy):
                return
            try:
                aimed = self._entry(handle)
            except Escalation as exc:
                if exc.code != "STALE_PAGE":
                    raise
                # The hover would come onto a control that does not take a
                # press: never hovered, the item skipped unread either way.
                return
            try:
                self._move_onto(aimed)
            finally:
                _let_go_aim(aimed)

        try:
            self.k._step(enter, settle=True)
        finally:
            _let_go([handle])

    def _entry(self, handle: Any) -> Aimed:
        """The point the pointer enters body ``handle`` at, checked before
        it comes as a press is (:meth:`PlaywrightAnchorKernel._lock_on`):
        a point on the body itself, never on a control in it or over it
        (Copy), painted and taking a press as the scripts and DevTools have
        it there; ``STALE_PAGE`` for none. The hover goes to this point, not
        the body's middle: a Copy checked only where it is pressed may be
        entered elsewhere."""
        k = self.k
        handle.scroll_into_view_if_needed(timeout=k.timeout_ms)
        at = k._aim(handle)
        try:
            aimed = k._lock_on(handle, at)
            if not aimed[2].evaluate(_HIT_PRESSABLE_JS, handle):
                raise Escalation("STALE_PAGE", "the body does not take the pointer")
        except BaseException:
            _let_go_aim(at)
            raise
        return aimed

    def _leave(self, handle: Any) -> None:
        """Bring the pointer off body ``handle``: a pointer left on the body
        across a scroll would never enter the item now there, whose copy
        control shows only as the pointer enters."""
        k = self.k
        k._pointer_moved()
        off = handle.evaluate(_OFF_POINT_JS)
        # A body filling the viewport covers every point in it: the pointer
        # leaves it only by leaving the viewport (Chromium sends
        # pointerleave for a move to (-1, -1)).
        with k._gone_is_stale():
            k.page.mouse.move(*(off if off is not None else (-1, -1)))

    def _move_onto(self, aimed: Aimed) -> None:
        """Bring the pointer to ``aimed`` (:meth:`_entry`), checked with the
        pointer already off the body (:meth:`_leave`)."""
        with self.k._gone_is_stale():
            self.k.page.mouse.move(aimed[4], aimed[5])

    def point_at_copy(self) -> None:
        """Bring the pointer onto the body, then onto Copy, pressing nothing:
        a copy control shown only on hover shows, and the caller checks the
        page again, the pointer already where :meth:`copy_body` presses.

        The copy controls the body's hover shows must be those shown once
        the pointer is on Copy: one that turns into another note's as the
        pointer reaches it ("Copy note 1" to "Copy note 2") halts
        ``WRONG_RECORD``, nothing pressed.
        """
        self._copy_point = None

        def point() -> tuple[float, float]:
            handle = self._shown_element(self.a["body_anchor"])
            if handle is None:
                raise Escalation("STALE_PAGE", "the body is not on screen")
            try:
                # Off the body first, as point_at_body does: a Copy shown on
                # the body, as that move left it, is checked next, in view or
                # not: brought onto the body, the pointer may enter it there.
                self._leave(handle)
                if not self._takes_press_unhovered(self.a["copy_anchor"]):
                    raise Escalation("STALE_PAGE", "the control does not take a press")
                aimed = self._entry(handle)
                try:
                    self._move_onto(aimed)
                finally:
                    _let_go_aim(aimed)
            finally:
                _let_go([handle])
            self.k.settle()
            shown = self.page_digest()
            at = self._point_at(self.a["copy_anchor"])
            self.k.settle()
            if not _same_page(self.page_digest(), shown):
                raise Escalation(
                    "WRONG_RECORD", "the note changed as the pointer reached Copy"
                )
            return at

        self._copy_point = self.k._step(point, settle=True)

    def next_state(self) -> bool | None:
        # Only a Next control on screen counts: a hidden one, disabled or
        # not, says nothing about the item shown.
        states = {on for _text, on in self._visible(self.a["next_anchor"])}
        if not states:
            return None
        if len(states) > 1:
            raise Escalation("NEXT_UNKNOWN", "Next is shown enabled and disabled")
        return states.pop()

    def point_at_next(self) -> None:
        """Move the pointer onto the shown Next control, without pressing it.

        The caller checks the item again before :meth:`advance` presses it,
        there, the pointer not moved again: a page that changes the item as
        the pointer arrives is caught.
        """
        self._next_point = None
        self._next_point = self.k._step(
            lambda: self._point_at(self.a["next_anchor"]), settle=True
        )

    def advance(self) -> None:
        anchor = self.a["next_anchor"]
        k = self.k
        point, self._next_point = self._next_point, None
        # Only a page with no Next pointed at turns by scrolling: a Next the
        # pointer was brought onto that is gone now halts (_still_under).
        if point is None:
            if self._visible(anchor):
                # Shown only after it was looked for: never pointed at and
                # checked, its hover may bring up another item, skipped
                # unread by the press.
                raise Escalation(
                    "STALE_PAGE", "Next showed after the page was read without it"
                )
            # DevTools rests before the page scrolls (_dom_rest).
            k._dom_rest()
            k.page.mouse.wheel(0, 600)
            return

        def check() -> None:
            # Next must still be where :meth:`point_at_next` left the
            # pointer: one moved there brought another item up.
            self._still_under(anchor, point, "NEXT_UNKNOWN")

        k._step(
            lambda: self._press_in_place(anchor, point, "NEXT_UNKNOWN"),
            settle=True,
            anchor_id=anchor,
            check=check,
            count_at_press=True,
        )

    def wait(self, seconds: float) -> None:
        self.k.wait(seconds)


class _PlaywrightListDetailPager(_PlaywrightPager):
    def _rows(
        self, keep: bool = False, pressing: int | None = None
    ) -> tuple[list[Any], str]:
        """One look at the list: its shown rows and the digest of what each
        one is (:data:`_ROWS_JS`), found, shown and read in one task: a row
        shown only once another went is never counted beside it. A
        selector only Playwright parses is matched in that task too
        (:data:`_PW_QUERY_JS`); one no task can match halts ``STALE_PAGE``,
        never found by a Playwright query apart from the read.

        With ``keep``, each row is its element, bound to the authorized
        origin, for the caller to press and then dispose of
        (:func:`_let_go`); without, each is its ``[text, identity]`` alone,
        and the look leaves no handle in the browser: a count or a digest
        taken any number of times holds none.

        A row kept attached but hidden (opacity 0, ``visibility: hidden``,
        no box) is never counted or opened.

        A look that reads a submit row or a form-associated element in a
        form is taken again once the check of the page's ``formdata``
        listeners is set up (:meth:`PlaywrightAnchorKernel._mark_formdata_heard`),
        so no payload is ever built where page code would hear it; with
        ``pressing``, the shown row of that index, about to be pressed,
        halts ``STALE_PAGE`` when what it sends is page code's to make
        (:data:`_OPAQUE`): never pressed.
        """
        k = self.k
        selector = k.catalog.spec(self.a["item_anchor"]).selector
        k.require_origin()
        left = k._left_origin
        got = None
        heard: bool | None = None
        try:
            # Every look from the marks on, a retaken one too, rests
            # DevTools however it ends.
            k._mark_closed_hidden()
            while True:
                heard = k._heard_fresh(heard)
                if keep:
                    got = k.page.evaluate_handle(_ROWS_JS, [selector, True, heard])
                    try:
                        rows, forms = got.evaluate("g => [g[0], g[2] || []]")
                    except BaseException:
                        _let_go([got])
                        raise
                else:
                    looked = k.page.evaluate(_ROWS_JS, [selector, False, heard])
                    rows = looked[0]
                    forms = looked[2] if len(looked) > 2 else []
                if rows != _ASK_HEARD or heard is not None:
                    break
                _let_go([got])
                got = None
                heard = k._mark_formdata_heard()
            k._heard_held(heard)
            k._still_home(left)
            if rows == _NOT_CSS:
                raise Escalation("STALE_PAGE", "the list cannot be read in one look")
            if rows == _UNREADABLE:
                raise Escalation(
                    "STALE_PAGE", "the list shows rows that cannot be read"
                )
            if rows == _ASK_HEARD:
                raise Escalation("STALE_PAGE", "the list's forms cannot be read")
            # A form holding a form-associated element: its payload built
            # apart, never in the look (_FORM_PAYLOADS_JS); each in its
            # place, second last in what the look read of the form.
            apart = [
                f
                for f in forms
                if isinstance(f[-2], str) and f[-2].startswith(_PAYLOAD_LATER)
            ]
            if apart:
                for form, built in zip(apart, k._form_payloads(len(apart))):
                    form[-2] = built
            shown = [(i, row) for i, row in enumerate(rows) if row]
            if (
                pressing is not None
                and 0 <= pressing < len(shown)
                and [".sent", _OPAQUE]
                in (a for _n, at in shown[pressing][1][1] for a in at)
            ):
                raise Escalation(
                    "STALE_PAGE", "page code makes what the row's form sends"
                )
            if pressing is not None and 0 <= pressing < len(shown):
                # What the row about to be pressed is, its forms written
                # out: the last look before the press reads it again.
                self._pressing = _row_identity(shown[pressing][1][1], forms)
            said = [json.dumps([" ".join(str(r[0]).split()), r[1]]) for _, r in shown]
            # The forms the rows name (by place), each read once in the
            # look, each File in them by what it holds too.
            said.append(json.dumps(forms))
            digest = hashlib.sha256("\n".join(said).encode("utf-8")).hexdigest()
            if not keep:
                return [row for _, row in shown], digest
            els = got.get_property("1")
            held: list[Any] = []
            try:
                for i, _row in shown:
                    held.append(els.get_property(str(i)).as_element())
                return [k._bind(h, left) for h in held], digest
            except BaseException:
                _let_go(held)
                raise
            finally:
                _let_go([els])
        finally:
            _let_go([got])
            # The forms' marks read, DevTools stops watching the page.
            k._dom_rest()

    def detail_identity_text(self) -> str:
        return self._identity_of(self.a["detail_identity_anchor"])

    def item_count(self) -> int:
        return len(self._rows()[0])

    def page_digest(self) -> str:
        return self._rows()[1]

    def list_snapshot(self) -> tuple[int, str]:
        items, digest = self._rows()
        return len(items), digest

    def open_item(
        self,
        index: int,
        digest: str | None = None,
        identity: Mapping[str, str] | None = None,
    ) -> None:
        anchor = self.a["item_anchor"]
        #: Every handle the press takes, let go once it is sent or halted.
        held: list[Any] = []

        def click() -> Any:
            left = self.k._left_origin
            # The row is taken from the look that is checked: after any
            # dialog, right before the press; what it is (its links, its
            # form and what that sends) is read again in the last look.
            self._pressing = None
            items, now = self._rows(keep=True, pressing=int(index))
            held.extend(items)
            pressing = self._pressing
            # The record the list is for: the one the caller checked
            # (``identity``), and its whole header as it reads before the
            # pointer moves, both: a hover that turns only its record
            # number ("ID 100" to "ID 200") under the name checked is
            # another record. The rows leave it out. (A pager with no
            # header declared has none to check; collection needs one.)
            has_header = bool(self.a.get("identity_anchor"))
            header = self.identity_text() if has_header else None

            def same_record(shown: str | None) -> None:
                if shown != header or (
                    identity and not _identity_matches(str(shown), identity)
                ):
                    raise Escalation(
                        "WRONG_RECORD", "identity header changed as the pointer came"
                    )

            # A header already turned to another record before the pointer
            # comes is never taken for the one meant: nothing is hovered.
            if has_header:
                same_record(header)
            if digest is not None and now != digest:
                raise Escalation("STALE_PAGE", "list changed before the item opened")
            if not 0 <= int(index) < len(items):
                raise Escalation("STALE_PAGE", "the list item is not on screen")
            skip = 0
            while True:
                # A row of no height shows only what overflows it: that is
                # what a person clicks, and the click reaches the row.
                found = items[int(index)].evaluate_handle(_CLICK_TARGET_JS, skip)
                held.append(found)
                props = [found.get_property(i) for i in ("0", "3", "4")]
                held.extend(props)
                target, hit, chain = (
                    props[0].as_element(),
                    props[1].as_element(),
                    props[2],
                )
                if target is None or hit is None:
                    raise Escalation(
                        "STALE_PAGE", "the list item shows nothing to click"
                    )
                target = self.k._bind(target, left)
                x, y = found.evaluate("f => [f[1], f[2]]")
                # The elements from the one hit up to the row, taken in the
                # task that found the point: a page changed after it is
                # another chain.
                at = (float(x), float(y), hit, chain)
                # A point DevTools finds on a control inside a closed shadow
                # root (a switch in the row's middle), disabled or not, is
                # passed for the next.
                if not _closed_control(self.k._lock_on(target, at, True)[7]):
                    break
                skip += 1
            row = items[int(index)]

            def same_list() -> None:
                # The whole list read again with the pointer on the row,
                # every row's links and attributes too, and the row the
                # same element: a hover that sends the row elsewhere, or
                # changes another, is another list.
                again, after = self._rows(keep=True, pressing=int(index))
                held.extend(again)
                if after != now or not again[int(index)].evaluate(
                    "(a, b) => a === b", row
                ):
                    raise Escalation(
                        "STALE_PAGE", "the list changed as the pointer came"
                    )

            # The record's header is read in the last look before the
            # button goes down, in the task that checks the row is still
            # what the pointer hits (same_record), after every other check:
            # a hover that turns only the header to another record ("Lopez,
            # Ben"), at once or a moment later, opens nothing on its list.
            check = (
                (
                    self.k.catalog.spec(self.a["identity_anchor"]).selector,
                    lambda texts: same_record(self._one_identity(texts)),
                )
                if has_header
                else None
            )
            return self.k._click_now(
                target, anchor, at, row, same_list, check, pressing
            )

        try:
            self.k._step(click, settle=True, anchor_id=anchor, count_at_press=True)
        finally:
            _let_go(held)

    def detail_ready(self) -> bool:
        return self._shown(self.a["detail_ready_anchor"])

    def detail_digest_of(self, fields: Mapping[str, str]) -> str:
        text = "\n".join(fields.get(name, "") for name in self.a["fields"])
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def detail_digest(self) -> str:
        return self.detail_digest_of(self.read_detail())

    def read_detail(self) -> dict[str, str]:
        return self.read_fields()

    def read_detail_snapshot(self) -> tuple[str, dict[str, str]]:
        """The detail's identity header and fields, read in one task
        (:meth:`_fields_with`)."""
        return self._fields_with(self.a["detail_identity_anchor"])

    def back(self) -> None:
        k = self.k
        back = self.a.get("back_anchor")
        if back:
            k._step(
                lambda: k._act(back, lambda h: k._click_now(h, back)),
                settle=True,
                anchor_id=back,
                count_at_press=True,
            )
        else:
            k._step(lambda: k.page.go_back(), settle=True)
        # History can lead anywhere: the page must still be on the origin.
        k.require_origin()

    def next_state(self) -> bool | None:
        if self._shown(self.a["next_anchor"]):
            return True
        if self._shown(self.a["next_disabled_anchor"]):
            return False
        return None


class RecordingKernel:
    """Wrap a kernel and record each call as a demonstration trace event."""

    def __init__(self, inner: PlaywrightAnchorKernel) -> None:
        self.inner = inner
        self.events: list[dict[str, Any]] = []

    @property
    def today(self) -> DateParam:
        return self.inner.today

    def fill(self, anchor_id: str, text: str) -> None:
        self.inner.fill(anchor_id, text)
        self.events.append({"op": "fill", "anchor": anchor_id, "value": str(text)})

    def click(self, anchor_id: str) -> None:
        self.inner.click(anchor_id)
        self.events.append({"op": "click", "anchor": anchor_id})

    def click_row(self, anchor_id: str, index: int) -> None:
        self.inner.click_row(anchor_id, index)
        self.events.append(
            {"op": "click_row", "anchor": anchor_id, "index": int(index)}
        )

    def read_text(self, anchor_id: str) -> str:
        out = self.inner.read_text(anchor_id)
        self.events.append({"op": "read_text", "anchor": anchor_id, "result": out})
        return out

    def is_visible(self, anchor_id: str) -> bool:
        out = self.inner.is_visible(anchor_id)
        self.events.append({"op": "is_visible", "anchor": anchor_id, "result": out})
        return out

    def read_table(self, anchor_id: str) -> list[dict[str, str]]:
        out = self.inner.read_table(anchor_id)
        self.events.append({"op": "read_table", "anchor": anchor_id, "result": out})
        return out

    def date(self, text: str) -> DateParam:
        return self.inner.date(text)

    def escalate(self, code: str) -> None:
        self.inner.escalate(code)

    def collect_paginated(self, **kwargs: Any) -> list[dict[str, str]]:
        out = self.inner.collect_paginated(**kwargs)
        args = {k: v for k, v in kwargs.items()}
        self.events.append({"op": "collect_paginated", "args": args, "result": out})
        return out

    def collect_list_and_detail(self, **kwargs: Any) -> list[dict[str, str]]:
        out = self.inner.collect_list_and_detail(**kwargs)
        self.events.append(
            {"op": "collect_list_and_detail", "args": dict(kwargs), "result": out}
        )
        return out


# ---------------------------------------------------------------------------
# Home-state recovery
# ---------------------------------------------------------------------------


def recover_home_state(
    kernel: PlaywrightAnchorKernel, *, home_url: str | None = None
) -> None:
    """Bring the app back to its home screen before an item is claimed.

    Answers known dialogs, clicks the catalog's close controls until the home
    anchor shows, and reloads when nothing else helps. An unknown dialog
    escalates instead of being clicked away.
    """
    cat = kernel.catalog
    for attempt in range(12):
        if home_url and not kernel.on_origin():
            # Off the authorized origin nothing may be clicked: go home.
            kernel.goto(home_url)
        kernel.clear_interrupts()
        if kernel.is_visible(cat.home_anchor):
            return
        for anchor in cat.close_anchors:
            if kernel.is_visible(anchor):
                kernel.click(anchor)
                break
        else:
            if home_url and attempt % 3 == 2:
                kernel.goto(home_url)
            else:
                kernel.wait(0.1)
    raise Escalation("HOME_NOT_REACHED", "could not return to the home screen")


# ---------------------------------------------------------------------------
# Crystallization: unseen dialog -> one human answer -> branch table patch
# ---------------------------------------------------------------------------


@dataclass
class Resolution:
    """A person's answer to one unseen dialog."""

    chosen_option: str
    operator_id: str


def _signed_resolution(
    card: Mapping[str, Any], resolution: Resolution
) -> dict[str, Any]:
    from openadapt_flow.cloud_prepare_bridge import compute_resolution_sha256

    slot = card["unresolved_slots"][0]
    slot_idx = str(slot["control_idx"])
    payload: dict[str, Any] = {
        "schema_version": "prepare_signoff_v1",
        "card_id": card["card_id"],
        "portal_origin": card["portal_origin"],
        "action": "approve",
        "resolution": {
            "card_id": card["card_id"],
            "operator_id": resolution.operator_id,
            "slot_bindings": {slot_idx: resolution.chosen_option},
            "approve_all": False,
            "resolved_at_utc": dt.datetime.now(dt.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        },
        "merged_bindings": {slot_idx: resolution.chosen_option},
        "zero_phi_verified": True,
    }
    payload["payload_sha256"] = compute_resolution_sha256(payload)
    return payload


class CrystallizationLoop:
    """Turn one answered unseen dialog into a checked branch-table entry.

    ``resolver`` is the person (or, in tests, a scripted teacher) who sees a
    zero-PHI PrepareCard and picks an option. The answer is spliced with
    ``splice_prepare_branch``; then every dialog answered so far is matched
    again and must give the same option. If the regression check fails the
    table is restored and the item stays escalated.
    """

    def __init__(
        self,
        state: InterruptState,
        *,
        resolver: Callable[[Mapping[str, Any]], Resolution],
        field_label: str = "Dialog Choice",
    ) -> None:
        self.state = state
        self.resolver = resolver
        self.field_label = field_label
        self.cards: list[dict[str, Any]] = []
        self.patches = 0

    def crystallize(
        self, snapshot: ModalSnapshot, *, known_phi_values: Sequence[str]
    ) -> Any:
        from openadapt_flow.compiler.living_program import (
            LivingBranchTable,
            splice_prepare_branch,
        )
        from openadapt_flow.pixel_prepare_card import extract_pixel_prepare_card

        if not snapshot.screenshot_png:
            raise ValueError("snapshot needs a screenshot before it can become a card")
        card = extract_pixel_prepare_card(
            before_png=None,
            after_png=snapshot.screenshot_png,
            portal_origin=snapshot.origin or self.state.portal_origin,
            field_label=self.field_label,
            ocr_fn=lambda _png: card_ocr_words(snapshot.words),
            known_phi_values=tuple(known_phi_values),
        )
        resolution = self.resolver(card)
        backup = LivingBranchTable.model_validate(self.state.table.model_dump())
        branch = splice_prepare_branch(
            self.state.table,
            card=card,
            resolution_payload=_signed_resolution(card, resolution),
            modal_ocr_words=snapshot.words,
            remember_rule=True,
        )
        failures = self.regression_failures(
            extra=InterruptRecord(
                snapshot.words,
                snapshot.options,
                resolution.chosen_option,
                snapshot.origin,
            )
        )
        if failures:
            self.state.table.branches[:] = backup.branches
            raise Escalation("REGRESSION_FAILED", f"{failures} earlier dialogs changed")
        self.cards.append(card)
        self.patches += 1
        return branch

    def regression_failures(self, *, extra: InterruptRecord | None = None) -> int:
        records = list(self.state.history) + ([extra] if extra else [])
        failures = 0
        for rec in records:
            branch = self.state.table.match(
                modal_ocr_words=rec.words,
                observed_options=rec.options,
                portal_origin=rec.origin or self.state.portal_origin,
            )
            if branch is None or branch.chosen_option != rec.chosen:
                failures += 1
        return failures


# ---------------------------------------------------------------------------
# Batch runner
# ---------------------------------------------------------------------------


@dataclass
class ItemOutcome:
    item_key: str
    status: str
    escalation: str = ""
    receipt: dict[str, Any] | None = None
    attempts: int = 0


@dataclass
class BatchReport:
    outcomes: list[ItemOutcome] = field(default_factory=list)
    skipped_committed: list[str] = field(default_factory=list)
    #: Rows the lease says are committed but whose result file is gone.
    missing_results: list[str] = field(default_factory=list)
    crystallizations: int = 0
    llm_calls: int = 0
    halts: list[dict[str, Any]] = field(default_factory=list)


def read_worklist(path: str | Path) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as fh:
        return [dict(row) for row in csv.DictReader(fh)]


def _slug(key: str) -> str:
    return re.sub(r"[^\w.-]", "_", key)


def item_file_name(key: str) -> str:
    """Result and receipt file name for an item key.

    The readable slug alone is not unique ("A/B" and "A_B" both become
    "A_B"), so a short digest of the exact key follows it.
    """
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"{_slug(key)}_{digest}.json"


def _key_record_path(output_dir: str | Path, name: str) -> Path:
    """Where the runner records the exact key a result file was written for."""
    return Path(output_dir) / "keys" / name


def _write_key_record(output_dir: str | Path, name: str, key: str) -> None:
    _atomic_write(_key_record_path(output_dir, name), canonical_json({"key": key}))


def _recorded_key(output_dir: str | Path, name: str) -> str | None:
    try:
        stored = json.loads(_key_record_path(output_dir, name).read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(stored, Mapping) or not isinstance(stored.get("key"), str):
        return None
    return stored["key"]


def _result_for_key(
    path: Path, key: str, key_field: str | None, recorded: str | None
) -> bytes | None:
    """The bytes of ``path``, read once, when they store exactly ``key``.

    ``recorded`` is the key the runner recorded for this file; when present
    it must be ``key``. With ``key_field``, its stored value must be the key
    too. Without ``key_field``, the recorded key is the only proof: some
    other field that happens to hold the key ("related_id") proves nothing.
    """
    if recorded is not None and recorded != key:
        return None
    if key_field is None and recorded is None:
        return None
    try:
        raw = path.read_bytes()
        stored = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(stored, Mapping):
        return None
    if key_field is None:
        return raw
    value = stored.get(key_field)
    if (
        not isinstance(value, (str, int, float))
        or isinstance(value, bool)
        or canonical_item_key(value) != key
    ):
        return None
    return raw


def _load_result(
    output_dir: str | Path,
    key: str,
    *,
    key_field: str | None,
    others: Iterable[str],
) -> tuple[Path, bytes] | None:
    """The verified result file of ``key`` and the exact bytes checked."""
    results = Path(output_dir) / "results"
    path = results / item_file_name(key)
    if path.exists():
        recorded = _recorded_key(output_dir, path.name)
        raw = _result_for_key(path, key, key_field, recorded)
        return None if raw is None else (path, raw)
    legacy = results / f"{_slug(key)}.json"
    if key_field is None or not legacy.exists():
        return None
    if any(o != key and _slug(o) == _slug(key) for o in others):
        return None  # ambiguous: two keys share the legacy name
    raw = _result_for_key(legacy, key, key_field, None)
    if raw is None:
        return None
    _write_key_record(output_dir, path.name, key)
    _atomic_write_bytes(path, raw)
    legacy_receipt = Path(output_dir) / "receipts" / legacy.name
    if legacy_receipt.exists():
        _atomic_write_bytes(
            Path(output_dir) / "receipts" / path.name, legacy_receipt.read_bytes()
        )
        legacy_receipt.unlink()
    legacy.unlink()
    return path, raw


def find_result_file(
    output_dir: str | Path,
    key: str,
    *,
    key_field: str | None = None,
    others: Iterable[str] = (),
) -> Path | None:
    """The result file of ``key``, adopting a legacy slug-only file.

    A file is accepted only when it stores exactly this key: the key the
    runner recorded for it, when there is one, and its ``key_field`` value;
    without ``key_field``, the recorded key alone.
    Earlier runs named a result ``{slug}.json``. Such a file is adopted
    (and moved to the current name, with its receipt) only when
    ``key_field`` is given, its stored key matches, and no other key in
    ``others`` has the same slug; the exact bytes that were checked are the
    bytes written. Otherwise None.
    """
    found = _load_result(output_dir, key, key_field=key_field, others=others)
    return None if found is None else found[0]


def _atomic_write(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class BatchQueueRunner:
    """Run a checked program over every worklist row, one claimed row at a time."""

    def __init__(
        self,
        *,
        program: Callable[[RecordView, Any], dict[str, Any]],
        kernel: PlaywrightAnchorKernel,
        input_schema: Mapping[str, str],
        key_field: str,
        lease: SharedWorkLease,
        app: str,
        output_dir: str | Path,
        signing_key: Any,
        home_url: str | None = None,
        crystallizer: CrystallizationLoop | None = None,
        llm_call_counter: Callable[[], int] = lambda: 0,
        known_phi_values: Callable[[RecordView], Sequence[str]] = lambda r: (),
        max_attempts: int = 3,
        lease_wait_s: float = 30.0,
    ) -> None:
        self.program = program
        self.kernel = kernel
        self.input_schema = dict(input_schema)
        self.key_field = key_field
        self.lease = lease
        self.app = app
        self.output_dir = Path(output_dir)
        self.signing_key = signing_key
        self.home_url = home_url
        self.crystallizer = crystallizer
        self.llm_call_counter = llm_call_counter
        self.known_phi_values = known_phi_values
        self.max_attempts = max_attempts
        self.lease_wait_s = lease_wait_s
        self.results_dir = self.output_dir / "results"
        self.receipts_dir = self.output_dir / "receipts"

    def _row_values(self, record: RecordView) -> list[str]:
        """Values on a confirmation screen that would show it is this row.

        The row key, name parts and dates. Other labels are left out: a
        status-like value ("OK", "Yes") on screen says nothing about which
        row was saved.
        """
        out = [str(getattr(record, self.key_field))]
        for key, kind in self.input_schema.items():
            value = getattr(record, key)
            if kind == "name":
                out += [value.last, str(value)]
            elif kind == "date":
                out.append(str(value))
        return [v for v in out if v.strip()]

    def _wrapped(
        self, record: RecordView, holder: dict[str, Any]
    ) -> Callable[..., Any]:
        from openadapt.wrap_sdk import wrap

        def extract(item_key: str, fence: int, attempt: int) -> dict[str, Any]:
            # ``fence`` and ``attempt`` make each try its own wrap request: a
            # halt before any write may be taught and retried. After a write,
            # the runner never retries and the lease marker blocks takeover.
            output = self.program(record, self.kernel)
            if not isinstance(output, Mapping):
                raise Escalation("BAD_OUTPUT", "program must return a dict")
            key = getattr(record, self.key_field)
            if self.key_field in output:
                out_key = output[self.key_field]
                if (
                    not isinstance(out_key, (str, int, float))
                    or isinstance(out_key, bool)
                    or canonical_item_key(out_key) != canonical_item_key(key)
                ):
                    # The stored key must match the reader's type and canonical
                    # key checks: None must not overwrite "None", and another
                    # row's key must not be written beside this row's record.
                    raise Escalation(
                        "CONFLICTING_OUTPUT_KEY",
                        "the program returned another row's key",
                    )
            holder["output"] = {
                self.key_field: key,
                **dict(output),
            }
            # The receipt and wrap's ledger see only this zero-PHI summary.
            return {
                "item_key": item_key,
                "status": str(output.get("status", "")),
                "output_sha256": hashlib.sha256(
                    canonical_json(holder["output"]).encode("utf-8")
                ).hexdigest(),
            }

        rejections_before = self.kernel.rejections
        commits_before = self.kernel.commits_sent

        def check(summary: Mapping[str, Any]) -> bool:
            # Same-screen check a careful operator would make: the program
            # finished on a screen with no open dialog and no error message,
            # returned a status, every write it sent was answered, and nothing
            # was refused on the way. A refused save stays refused whatever
            # came after it. After a write, the screen must also have been
            # read back showing this row, not just any status.
            settled = self.kernel.settle_writes()
            ok = (
                settled
                and bool(summary.get("status"))
                and self.kernel.rejections == rejections_before
                and self.kernel.probe_modal() is None
                and not self.kernel.error_banner_visible()
            )
            if ok and self.kernel.commits_sent > commits_before:
                ok = self.kernel.row_acknowledged(self._row_values(record))
            return ok

        # A program over a catalog with no committing control only reads, so
        # repeating it after an interrupted attempt cannot duplicate anything.
        # Once a control can write, an uncertain attempt blocks retries.
        return wrap(
            extract,
            check=check,
            checked_how="same_screen",
            identity_keys=("item_key",),
            signing_key=self.signing_key,
            ledger=self.output_dir / "wrap-ledger.json",
            block_uncertain_retries=self.kernel.catalog.has_commits,
            return_receipt=True,
            name="demo_synthesis.process_record",
        )

    def _claim(self, key: str) -> Any:
        claim = self.lease.claim(self.app, key)
        if claim.decision is ClaimDecision.WAIT:
            rec = self.lease.wait(
                self.app, key, timeout_s=self.lease_wait_s, poll_s=0.2
            )
            if rec is not None and rec.state is LeaseState.COMMITTED:
                return self.lease.claim(self.app, key)
            claim = self.lease.claim(self.app, key)
        return claim

    def run(
        self,
        rows: Sequence[Mapping[str, str]],
        *,
        on_item_start: Callable[[str], None] | None = None,
    ) -> BatchReport:
        report = BatchReport()
        llm_before = self.llm_call_counter()
        keys = [
            canonical_item_key(str(row.get(self.key_field, "")).strip()) for row in rows
        ]
        for row in rows:
            record = parse_record(row, self.input_schema)
            key = canonical_item_key(getattr(record, self.key_field))
            recover_home_state(self.kernel, home_url=self.home_url)
            claim = self._claim(key)
            if claim.decision is ClaimDecision.SKIP_COMMITTED:
                report.skipped_committed.append(key)
                if (
                    find_result_file(
                        self.output_dir, key, key_field=self.key_field, others=keys
                    )
                    is None
                ):
                    report.missing_results.append(key)
                    report.outcomes.append(
                        ItemOutcome(key, "RESULT_MISSING", "COMMITTED_WITHOUT_RESULT")
                    )
                continue
            if not claim.granted:
                report.outcomes.append(
                    ItemOutcome(key, "NOT_CLAIMED", claim.decision.value)
                )
                continue
            if on_item_start is not None:
                on_item_start(key)
            outcome = self._run_item(record, key, claim, report)
            report.outcomes.append(outcome)
        report.llm_calls = self.llm_call_counter() - llm_before
        return report

    def _write_intent(self, claim: Any) -> Callable[[], None]:
        def mark() -> None:
            # Durable and fenced, before the click goes out: a crash right
            # after Save leaves the row HELD_UNCERTAIN, so no takeover can
            # send the write again.
            if not self.lease.mark_uncertain(claim, note="write_intent"):
                raise Escalation("LEASE_LOST", "write intent not recorded")

        return mark

    def _run_item(
        self, record: RecordView, key: str, claim: Any, report: BatchReport
    ) -> ItemOutcome:
        self.kernel.before_commit = self._write_intent(claim)
        try:
            return self._attempt_item(record, key, claim, report)
        finally:
            self.kernel.before_commit = None

    def _attempt_item(
        self, record: RecordView, key: str, claim: Any, report: BatchReport
    ) -> ItemOutcome:
        attempts = 0
        commits_before = self.kernel.commits_sent
        with self.lease.keep_alive(claim) as lost:
            while attempts < self.max_attempts:
                attempts += 1
                self.kernel.interrupts.reset_counts()
                holder: dict[str, Any] = {}
                try:
                    if attempts > 1:
                        # After a dialog was taught, start the row again from
                        # home. A dialog met on the way is this row's own.
                        recover_home_state(self.kernel, home_url=self.home_url)
                    result = self._wrapped(record, holder)(key, claim.fence, attempts)
                except Escalation as esc:
                    report.halts.append(
                        {"item_key": key, "code": esc.code, "attempt": attempts}
                    )
                    if self.kernel.commits_sent > commits_before:
                        # A write already went out for this row. Running the
                        # row again could send it twice, so the lease stays
                        # uncertain until a person reconciles it.
                        self.lease.mark_uncertain(
                            claim, note=f"halted_after_write:{esc.code}"
                        )
                        return ItemOutcome(
                            key, "UNCERTAIN", esc.code, attempts=attempts
                        )
                    if esc.code == "UNSEEN_MODAL" and self.crystallizer is not None:
                        try:
                            snap: ModalSnapshot = esc.snapshot
                            # Never capture another site's page.
                            self.kernel.require_origin()
                            snap.screenshot_png = self.kernel.screenshot()
                            self.crystallizer.crystallize(
                                snap, known_phi_values=self.known_phi_values(record)
                            )
                        except Escalation as failed:
                            esc = failed
                        else:
                            report.crystallizations += 1
                            continue
                    self.lease.release(claim, note=f"escalated:{esc.code}")
                    return ItemOutcome(key, "ESCALATED", esc.code, attempts=attempts)
                if lost.is_set():
                    return ItemOutcome(key, "LEASE_LOST", attempts=attempts)
                receipt = result.receipt.to_dict()
                if not result.ok or "output" not in holder:
                    if self.kernel.commits_sent > commits_before:
                        self.lease.mark_uncertain(
                            claim, note="check_failed_after_write"
                        )
                        return ItemOutcome(
                            key, "UNCERTAIN", "CHECK_FAILED", receipt, attempts
                        )
                    self.lease.release(claim, note="check_failed")
                    return ItemOutcome(
                        key, "CHECK_FAILED", receipt=receipt, attempts=attempts
                    )
                name = item_file_name(key)
                # The key first: a result file is never left without it.
                _write_key_record(self.output_dir, name, key)
                _atomic_write(self.results_dir / name, canonical_json(holder["output"]))
                _atomic_write(self.receipts_dir / name, canonical_json(receipt))
                if not self.lease.commit(claim, note="done"):
                    return ItemOutcome(
                        key, "LEASE_LOST", receipt=receipt, attempts=attempts
                    )
                return ItemOutcome(
                    key,
                    str(holder["output"].get("status", "")),
                    receipt=receipt,
                    attempts=attempts,
                )
        self.lease.release(claim, note="max_attempts")
        return ItemOutcome(key, "ESCALATED", "MAX_ATTEMPTS", attempts=attempts)


def assemble_output(
    output_dir: str | Path,
    keys: Sequence[str],
    *,
    key_field: str | None = None,
    committed: Iterable[str] = (),
) -> str:
    """Join per-item results into JSONL in worklist order.

    Every result file must store its key (see :func:`find_result_file`);
    the bytes verified are the bytes joined, from one read. A legacy
    slug-only result file is adopted when ``key_field`` proves it belongs
    to the key. A key in ``committed`` with no result file raises
    ``RESULT_MISSING`` instead of being left out silently.
    """
    canon = [canonical_item_key(k) for k in keys]
    must = {canonical_item_key(k) for k in committed}
    lines = []
    missing = []
    for key in canon:
        found = _load_result(output_dir, key, key_field=key_field, others=canon)
        if found is not None:
            lines.append(found[1].decode("utf-8"))
        elif key in must:
            missing.append(key)
    if missing:
        raise Escalation("RESULT_MISSING", f"{len(missing)} committed rows")
    return "\n".join(lines) + ("\n" if lines else "")


# ---------------------------------------------------------------------------
# Synthesizer
# ---------------------------------------------------------------------------

KERNEL_API_DOC = """\
Write exactly one Python function: def process_record(record, ctx):
It handles ONE worklist row and returns a dict that matches output_schema.
The runtime already handles pop-up dialogs, the worklist loop, claiming
rows and returning to the home screen. Do not handle those.

record: attributes named by input_schema. A "name" field has .last and
.first (strings). A "date_list" field is a list of date values. Date values
support <, <=, ==, min(), max(), .shift_days(n) (returns a date) and
.strftime("%m/%d/%Y") (returns a string).

ctx methods (anchor ids must be string literals from anchor_catalog):
  ctx.fill(anchor, text)            type text into a field
  ctx.click(anchor)                 click a control
  ctx.click_row(anchor, index)      click row number index (0-based) of a table
  ctx.read_table(anchor)            list of dicts, one per row, keyed by column header
  ctx.read_text(anchor)             visible text of a control
  ctx.is_visible(anchor)            True if the control is on screen
  ctx.date(text)                    parse MM/DD/YYYY screen text into a date value
  ctx.escalate(code)                stop this row and ask a person
  ctx.collect_paginated(item_anchor=..., next_anchor=..., copy_anchor=...,
      body_anchor=..., identity_anchor=..., empty_anchor=...,
      fields={"name": anchor, ...}, identity={"key": value, ...},
      skip_statuses=[...])
                                    copy every page of a paged list; returns a
                                    list of dicts with the fields plus "text";
                                    items whose "status" field is in
                                    skip_statuses are skipped (default: In
                                    Error); identity needs at least two values
                                    that the identity header must show.
  ctx.collect_list_and_detail(item_anchor=..., next_anchor=...,
      next_disabled_anchor=..., identity_anchor=...,
      detail_identity_anchor=..., detail_ready_anchor=..., back_anchor=...,
      empty_anchor=..., fields={"name": anchor, ...},
      identity={"key": value, ...}, skip_statuses=[...],
      status_fields=[...])
                                    open each item of a paged list, read the
                                    fields on its detail page, go back, and
                                    continue until Next is disabled; returns
                                    a list of dicts with the fields; items
                                    whose status_fields contain a skip status
                                    are skipped and status fields are dropped.
Call collect_paginated and collect_list_and_detail with the same keyword
arguments the demonstrations show, and pass their result through unchanged.
Both return an empty list only when empty_anchor names the list's empty
marker and it is on screen; a list with no rows and no marker escalates.

Rules (a static checker rejects the program otherwise):
- Only the one function. No imports, classes, nested functions, lambdas,
  try/except, raise, with, while, assert, global, f-strings or .format().
- Loops: for x in a list, for i in range(len(...)), or
  for i in loop_guard(max_iters=N) with a constant N <= 1000.
- Names starting with an underscore are not allowed.
- Builtins allowed: len range min max sorted enumerate zip any all sum abs
  list dict str int bool tuple reversed isinstance loop_guard.
- Value methods allowed: split strip lower upper strftime shift_days
  startswith endswith get append items keys values join replace.
- Never copy a name, identifier, date or note text from the demonstrations
  into the code. Read values from record or from the screen.
Reply with only the code in one ```python block.
"""


class SynthesisTransport(Protocol):
    calls: int

    def __call__(self, prompt: str) -> str: ...


#: Paid API key variables removed before starting a local subscription CLI.
PAID_KEY_ENV = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_API_KEY",
)


class LocalClaudeTransport:
    """Send one prompt to the local ``claude`` CLI with no tools.

    The CLI runs in an empty temporary directory with tools, MCP servers and
    customizations off, so it sees only the prompt. Paid API key variables
    are removed so the call uses the local subscription login.
    """

    def __init__(
        self,
        binary: str | None = None,
        *,
        timeout_s: float = 900.0,
        model: str | None = None,
    ) -> None:
        self.binary = binary or os.environ.get("OPENADAPT_SYNTH_CLAUDE", "claude")
        self.timeout_s = timeout_s
        self.model = model
        self.calls = 0
        self.sent: list[bytes] = []
        self.responses: list[dict[str, Any]] = []

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def __call__(self, prompt: str) -> str:
        env = {k: v for k, v in os.environ.items() if k not in PAID_KEY_ENV}
        cmd = [
            self.binary,
            "-p",
            "--output-format",
            "json",
            "--tools",
            "",
            "--safe-mode",
            "--strict-mcp-config",
            "--no-session-persistence",
        ]
        if self.model:
            cmd += ["--model", self.model]
        data = prompt.encode("utf-8")
        self.calls += 1
        self.sent.append(data)
        with tempfile.TemporaryDirectory(prefix="oa-synth-") as empty:
            proc = subprocess.run(
                cmd,
                input=data,
                capture_output=True,
                cwd=empty,
                env=env,
                timeout=self.timeout_s,
                check=False,
            )
        if proc.returncode != 0:
            raise RuntimeError(
                f"synthesizer CLI failed with exit code {proc.returncode}"
            )
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.responses.append(
            {
                k: reply.get(k)
                for k in ("is_error", "total_cost_usd", "num_turns", "duration_ms")
            }
        )
        if reply.get("is_error"):
            raise RuntimeError("synthesizer CLI reported an error")
        return str(reply.get("result", ""))


_CODE_BLOCK_RE = re.compile(r"```(?:python)?\s*\n(.*?)```", re.S)


def extract_code(reply: str) -> str:
    blocks = _CODE_BLOCK_RE.findall(reply)
    for block in blocks:
        if "def process_record" in block:
            return block.strip() + "\n"
    return reply.strip() + "\n"


@dataclass
class SynthesisResult:
    code: str
    attempts: int
    llm_calls: int
    firewall: FirewallResult
    lodo_passed: bool
    held_out_index: int
    egress_entries: int
    feedback: list[str] = field(default_factory=list)
    #: Anchors the demonstrations used: the only ones the program may call.
    allowed_anchors: tuple[str, ...] = ()
    #: Demonstration values the program may not hardcode.
    taint: TaintSet | None = None
    #: The demonstrated anchors as checked: exact selector, kind, value type,
    #: columns and whether the control writes.
    anchor_specs: tuple[dict[str, Any], ...] = ()
    #: :func:`program_bundle_sha256` of exactly what passed the firewall and
    #: the leave-one-out replay, computed when the replay passed. A result
    #: whose code, anchors or taint set changed afterwards no longer matches
    #: it and cannot be saved.
    verified_bundle_sha256: str = ""


#: Plain instruction words narration and descriptions may keep. Any other word
#: a person wrote, or the screen showed, leaves the machine only as a shifted
#: surrogate or as ``<OPAQUE_n>``.
_INSTRUCTION_VOCAB = frozenset(
    "a about above after again against all also an and any are as at be because "
    "been before being below between both but by can cannot could did do does "
    "doing down during each either else ending even ever every except few for "
    "from further had has have having here how however if into is it its itself "
    "just least less many might minus more most must neither never nor not now "
    "of off once only onto or otherwise our over own per plus rather same shall "
    "should since so some such than that the their them then there these they "
    "this those though through thus till too under unless until upon us very "
    "via was we were what whatever when whenever where whether which while who "
    "whose why will with within without would you your "
    "add added adds apply applied applies ask asks begin check checked checking "
    "checks choose chosen click clicked clicks collect collected compare "
    "compared contain contains copied copies copy copying count counted find "
    "finds found get gets give given go goes going keep keeps leave left look "
    "looks make makes mark marked matches match matching move moved need needs "
    "nothing open opened opens pick picked picks put read reads remember "
    "returned returns run runs say says see seen set sets show showed shown "
    "shows skip skipped skips take takes tell type typed types use used uses "
    "fit fits want wants write writes "
    "earliest latest earlier later first last next previous empty full new old "
    "same different exact exactly each every one two three four five six seven "
    "eight nine ten once twice person people patients chart charts row rows "
    "worklist banner banners page pages entry entries field fields mm dd yy yyyy".split()
)

_SCHEMA_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")
_SCHEMA_TYPES = frozenset({*INPUT_TYPES, *OUTPUT_ITEM_TYPES, "name", "text"})


def _schema_tokens(schema: Any) -> set[str]:
    """Words of an input or output schema; refuses anything but identifiers."""
    out: set[str] = set()
    if isinstance(schema, Mapping):
        for key, value in schema.items():
            if not _SCHEMA_KEY_RE.match(str(key)):
                raise ValueError("schema keys must be plain identifiers")
            out.add(str(key).lower())
            out |= _schema_tokens(value)
    elif isinstance(schema, (list, tuple)):
        for value in schema:
            out |= _schema_tokens(value)
    elif schema in _SCHEMA_TYPES:
        out.add(str(schema))
    else:
        raise ValueError("unknown schema type")
    return out


def _structural_vocab() -> frozenset[str]:
    """Fixed words free text (narration, screen labels) may keep as they are."""
    from openadapt_kernel.egress_guard import EgressPolicy

    return frozenset(EgressPolicy().effective_tokens() | _INSTRUCTION_VOCAB)


#: Developer names that leave the machine as they are, compared as whole
#: strings (case-folded). Every other schema key, declared column header and
#: anchor id leaves as ``field_n``, ``col_n`` or ``anchor_n``, even when each
#: of its words is an ordinary word: "May Day" is two words and a name.
_STRUCTURAL_NAMES = frozenset(
    "status state result results outcome reason action message error code type "
    "kind label value text title header body notes note comment comments flag "
    "count total page rows items id row_id record_id item_id patient name "
    "first_name last_name full_name dob date mrn date_of_birth birth_date "
    "visit_date due_date admit disch search go save submit next previous back "
    "close cancel home ok table grid list".split()
)


def _is_structural(name: str) -> bool:
    """True when ``name`` is exactly one of :data:`_STRUCTURAL_NAMES`."""
    return isinstance(name, str) and name.casefold() in _STRUCTURAL_NAMES


class _WireAliases:
    """Local aliases for developer names that are not structural words.

    Schema keys, declared column headers and anchor ids leave the machine as
    they are only when :func:`_is_structural` holds (a fixed whole-string
    list); any other name, such as a header that is a person's name or a key
    with a chart number in it, leaves as ``field_n``, ``col_n`` or
    ``anchor_n``. The returned program is translated back with
    :func:`_unalias_code`. Raw names never enter the egress allowlist.
    """

    def __init__(self, reserved: Iterable[str]) -> None:
        self.reserved = set(reserved)
        self.to_alias: dict[str, str] = {}
        self._counts: dict[str, int] = {}
        self._issued: set[str] = set()

    def name(self, real: str, prefix: str) -> str:
        if real in self.to_alias:
            return self.to_alias[real]
        if _is_structural(real):
            self._issued.add(real)
            return real
        n = self._counts.get(prefix, 0)
        while True:
            n += 1
            alias = f"{prefix}_{n}"
            if alias not in self.reserved:
                break
        self._counts[prefix] = n
        self.to_alias[real] = alias
        self._issued.add(alias)
        return alias

    def back(self) -> dict[str, str]:
        return {a: r for r, a in self.to_alias.items()}

    def schema(self, schema: Any) -> Any:
        if isinstance(schema, Mapping):
            return {
                self.name(str(k), "field"): self.schema(v) for k, v in schema.items()
            }
        if isinstance(schema, (list, tuple)):
            return [self.schema(v) for v in schema]
        return schema

    def text(self, text: str) -> str:
        """Put aliases in place of aliased names in narration or descriptions."""
        for real in sorted(self.to_alias, key=len, reverse=True):
            words = re.findall(r"[^\W_]+", real)
            if not words:
                continue
            pattern = (
                r"(?<![^\W_])" + r"[\W_]+".join(map(re.escape, words)) + r"(?![^\W_])"
            )
            text = re.sub(pattern, self.to_alias[real], text, flags=re.I)
        return text

    def wire_names(self) -> set[str]:
        """Every name given out: aliases and structural names kept as is."""
        return set(self._issued)


def _unalias_code(code: str, back: Mapping[str, str]) -> str:
    """Translate aliases in a returned program back to the real names."""
    if not back:
        return code
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code
    changed = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in back:
                node.value = back[node.value]
                changed = True
        elif isinstance(node, ast.Attribute) and node.attr in back:
            node.attr = back[node.attr]
            changed = True
    keywords = _UnaliasKeywords(back)
    tree = keywords.visit(tree)
    changed = changed or keywords.changed
    return ast.unparse(tree) + "\n" if changed else code


def _is_keyword_name(name: str | None) -> bool:
    return name is None or (name.isidentifier() and not keyword.iskeyword(name))


class _UnaliasKeywords(ast.NodeTransformer):
    """Put real names in place of aliased keyword names (``dict(field_1=x)``).

    A real name that is no identifier ("May Day") cannot be a keyword: a
    ``dict(...)`` call becomes a dict literal (``dict(base, field_1=x)``
    becomes ``{**base, "May Day": x}``); any other call gets it as
    ``**{"May Day": x}``, which :func:`verify_record_program_ast` refuses.
    """

    def __init__(self, back: Mapping[str, str]) -> None:
        self.back = back
        self.changed = False

    def visit_Call(self, node: ast.Call) -> ast.AST:  # noqa: N802 - ast API
        self.generic_visit(node)
        if not any(kw.arg in self.back for kw in node.keywords):
            return node
        self.changed = True
        reals = [
            self.back.get(kw.arg, kw.arg) if kw.arg else None for kw in node.keywords
        ]
        if all(_is_keyword_name(r) for r in reals):
            for kw, real in zip(node.keywords, reals):
                kw.arg = real
            return node
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "dict"
            and len(node.args) <= 1
            and all(r is not None for r in reals)
        ):
            # ``{**dict(base), ...}`` keeps the base's items first, accepts
            # pair sequences just like dict(), and stays metered via dict().
            base_values = [
                ast.Call(
                    func=ast.Name(id="dict", ctx=ast.Load()),
                    args=[arg],
                    keywords=[],
                )
                for arg in node.args
            ]
            return ast.copy_location(
                ast.Dict(
                    keys=[None] * len(base_values) + [ast.Constant(r) for r in reals],
                    values=[*base_values, *(kw.value for kw in node.keywords)],
                ),
                node,
            )
        kept: list[ast.keyword] = []
        spread = ast.Dict(keys=[], values=[])
        for kw, real in zip(node.keywords, reals):
            if _is_keyword_name(real):
                kw.arg = real
                kept.append(kw)
            else:
                spread.keys.append(ast.Constant(real))
                spread.values.append(kw.value)
        node.keywords = [*kept, ast.keyword(arg=None, value=spread)]
        return node


def _trace_arg_names(traces: Sequence[DemoTrace]) -> set[str]:
    """``fields`` and ``identity`` keys, field names a collector's
    arguments list (:data:`_FIELD_NAME_LISTS`) and item keys of paged
    results."""
    out: set[str] = set()
    for t in traces:
        for ev in t.events:
            args = ev.get("args")
            if isinstance(args, Mapping):
                for k in ("fields", "identity"):
                    if isinstance(args.get(k), Mapping):
                        out.update(f for f in args[k] if isinstance(f, str))
                for k in _FIELD_NAME_LISTS:
                    if isinstance(args.get(k), (list, tuple)):
                        out.update(f for f in args[k] if isinstance(f, str))
            if ev.get("op") in CTX_COLLECT_METHODS and isinstance(
                ev.get("result"), list
            ):
                for item in ev["result"]:
                    if isinstance(item, Mapping):
                        out.update(f for f in item if isinstance(f, str))
    return out


def _alias_trace(
    trace: dict[str, Any],
    aliases: _WireAliases,
    catalog: AnchorCatalog,
    output_schema: Mapping[str, Any],
) -> dict[str, Any]:
    """A shifted trace with schema keys, declared headers and anchor ids aliased."""

    def anchor(a: Any) -> Any:
        return aliases.name(a, "anchor") if isinstance(a, str) and a in catalog else a

    def arg_name(f: Any) -> Any:
        # ``fields``/``identity`` keys and item keys: whole names, aliased
        # unless structural, exactly like schema keys.
        return aliases.name(f, "field") if isinstance(f, str) else f

    def output(value: Any, schema: Any) -> Any:
        if isinstance(schema, list) and isinstance(value, list):
            return [output(v, schema[0]) for v in value]
        if isinstance(schema, Mapping) and isinstance(value, Mapping):
            return {
                aliases.name(k, "field") if k in schema else k: output(v, schema.get(k))
                for k, v in value.items()
            }
        return value

    events = []
    for ev in trace["events"]:
        out = dict(ev)
        if "anchor" in out:
            out["anchor"] = anchor(out["anchor"])
        if isinstance(out.get("args"), Mapping):
            args = dict(out["args"])
            for k, v in args.items():
                if k.endswith("_anchor"):
                    args[k] = anchor(v)
                elif k == "fields" and isinstance(v, Mapping):
                    args[k] = {arg_name(f): anchor(a) for f, a in v.items()}
                elif k == "identity" and isinstance(v, Mapping):
                    args[k] = {arg_name(f): x for f, x in v.items()}
                elif k in _FIELD_NAME_LISTS and isinstance(v, (list, tuple)):
                    args[k] = [arg_name(f) for f in v]
            out["args"] = args
        if ev.get("op") in CTX_COLLECT_METHODS and isinstance(out.get("result"), list):
            out["result"] = [
                {arg_name(f): x for f, x in item.items()}
                if isinstance(item, Mapping)
                else item
                for item in out["result"]
            ]
        if ev.get("op") == "read_table" and isinstance(out.get("result"), list):
            columns = catalog.spec(ev["anchor"]).columns
            out["result"] = [
                {
                    aliases.name(c, "col") if c in columns else c: v
                    for c, v in row.items()
                }
                if isinstance(row, Mapping)
                else row
                for row in out["result"]
            ]
        events.append(out)
    return {
        "record": {aliases.name(k, "field"): v for k, v in trace["record"].items()},
        "events": events,
        "output": output(trace["output"], output_schema),
    }


class TraceSynthesizer:
    """Write ``process_record`` from shifted demonstrations and check it.

    Only zero-PHI material goes out: shifted traces, narration, schemas, the
    anchor catalog description and the kernel API text. The payload is
    inspected by ``LocalEgressGuard`` and the exact bytes approved are the
    bytes sent. The allowlist is the guard's default vocabulary, a fixed list
    of instruction words, the fixed kernel API text, ``allowed_literals``,
    the wire names of schema keys, anchor ids and declared column headers
    (structural words, or local aliases for anything else; see
    :class:`_WireAliases`) and the surrogates the shifter itself produced.
    Narration, descriptions and screen text are shifted and vetted against
    that list; they never add words to it. Numeric leaves are inspected too.
    """

    def __init__(
        self,
        *,
        transport: Callable[[str], str],
        egress_ledger: str | Path,
        shifter: FormatPreservingPhiShifter,
        catalog: AnchorCatalog,
        input_schema: Mapping[str, str],
        output_schema: Mapping[str, Any],
        narration: str,
        max_attempts: int = 3,
    ) -> None:
        self.transport = transport
        self.egress_ledger = Path(egress_ledger)
        self.shifter = shifter
        self.catalog = catalog
        self.input_schema = dict(input_schema)
        self.output_schema = dict(output_schema)
        # Refuses anything but plain identifier keys and known types.
        _schema_tokens(self.input_schema)
        _schema_tokens(self.output_schema)
        self._aliases: _WireAliases | None = None
        self.narration = narration
        self.max_attempts = max_attempts
        self.llm_calls = 0
        self.sent_payloads: list[str] = []

    def _payload(
        self,
        today_ref: str,
        shifted: list[dict[str, Any]],
        narration: str,
        catalog_desc: list[dict[str, Any]],
        feedback: list[str],
    ) -> dict[str, Any]:
        assert self._aliases is not None
        payload: dict[str, Any] = {
            "instructions": KERNEL_API_DOC,
            "narration": narration,
            "input_schema": self._aliases.schema(self.input_schema),
            "output_schema": self._aliases.schema(self.output_schema),
            "anchor_catalog": catalog_desc,
            "today_ref": today_ref,
            "demonstrations": shifted,
        }
        if feedback:
            payload["checker_feedback"] = feedback
        return payload

    def _wire_aliases(
        self, catalog: AnchorCatalog, traces: Sequence[DemoTrace] = ()
    ) -> _WireAliases:
        """Wire names for every schema key, anchor id, declared header and
        kernel argument name (``fields``/``identity`` keys, item keys)."""
        reserved = set(catalog.anchors)
        for spec in catalog.anchors.values():
            reserved |= set(spec.columns)
        arg_names = _trace_arg_names(traces)
        reserved |= arg_names

        def keys(schema: Any) -> None:
            if isinstance(schema, Mapping):
                for k, v in schema.items():
                    reserved.add(str(k))
                    keys(v)
            elif isinstance(schema, (list, tuple)):
                for v in schema:
                    keys(v)

        keys(self.input_schema)
        keys(self.output_schema)
        aliases = _WireAliases(reserved)
        aliases.schema(self.input_schema)
        aliases.schema(self.output_schema)
        for spec in catalog.anchors.values():
            aliases.name(spec.anchor_id, "anchor")
            for col in spec.columns:
                aliases.name(col, "col")
        for name in sorted(arg_names):
            aliases.name(name, "field")
        return aliases

    def _wire_catalog(
        self, catalog: AnchorCatalog, aliases: _WireAliases
    ) -> list[dict[str, Any]]:
        out = []
        for item in catalog.describe():
            item = dict(item)
            item["anchor"] = aliases.name(item["anchor"], "anchor")
            if "description" in item:
                item["description"] = self.shifter.vet_text(
                    aliases.text(item["description"])
                )
            if "columns" in item:
                item["columns"] = {
                    aliases.name(c, "col"): t for c, t in item["columns"].items()
                }
            out.append(item)
        return out

    def _vocabulary(
        self, static_parts: Any, allowed: Iterable[str], aliases: _WireAliases
    ) -> frozenset[str]:
        """Fixed words, allowed literals and wire names; never data or narration."""
        from openadapt_kernel.egress_guard import EgressPolicy

        declared: set[str] = set()

        def collect(value: Any) -> None:
            if isinstance(value, str):
                declared.update(t.lower() for t in re.findall(r"\w+", value))
            elif isinstance(value, Mapping):
                for k, v in value.items():
                    collect(str(k))
                    collect(v)
            elif isinstance(value, (list, tuple)):
                for v in value:
                    collect(v)

        collect(static_parts)
        collect(list(allowed))
        collect(list(_SCHEMA_TYPES))
        for name in aliases.wire_names():
            # The alias or structural name itself and each of its words; the
            # number of an alias ("12" in "field_12") is not a word.
            declared.add(name.lower())
            declared.update(
                p.lower() for p in re.split(r"[_\W]+", name) if p and not p.isdigit()
            )
        return frozenset(
            EgressPolicy().effective_tokens() | _INSTRUCTION_VOCAB | declared
        )

    def _policy(self, vocabulary: frozenset[str]) -> Any:
        from openadapt_kernel.egress_guard import EgressPolicy

        return EgressPolicy(
            extra_allowed_tokens=frozenset(
                vocabulary | {t.lower() for t in self.shifter.output_vocabulary()}
            ),
            inspect_numeric_leaves=True,
        )

    def synthesize(
        self,
        traces: Sequence[DemoTrace],
        *,
        replay: Callable[[str, DemoTrace], dict[str, Any]],
        held_out_index: int = -1,
        tainted_extra: Iterable[str] = (),
        allowed_literals: Iterable[str] = (),
    ) -> SynthesisResult:
        """Synthesize from all traces but one and replay the held-out one.

        ``allowed_literals`` are values a program must write itself, such as
        the status codes named in the narration; they are not treated as
        hardcoded demonstration values.
        """
        from openadapt_kernel.egress_guard import EgressBlockedError, LocalEgressGuard

        if len(traces) < 3:
            raise ValueError("need at least three demonstrations")
        allowed_literals = tuple(allowed_literals)
        held = held_out_index % len(traces)
        train = [t for i, t in enumerate(traces) if i != held]
        used: set[str] = set()
        for t in traces:
            used |= t.anchors_used()
        catalog = self.catalog.restricted_to(used)
        static_parts = (
            {
                "i": KERNEL_API_DOC,
                "keys": [
                    "instructions",
                    "narration",
                    "input_schema",
                    "output_schema",
                    "anchor_catalog",
                    "today_ref",
                    "demonstrations",
                    "checker_feedback",
                    "record",
                    "events",
                    "output",
                    "op",
                    "anchor",
                    "value",
                    "result",
                    "args",
                    "index",
                    "kind",
                    "description",
                    "columns",
                    "OPAQUE",
                ],
                "fb": list(_FEEDBACK_VOCAB),
            },
        )
        aliases = self._wire_aliases(catalog, traces)
        self._aliases = aliases
        vocabulary = self._vocabulary(static_parts, allowed_literals, aliases)
        self.shifter.vocabulary = vocabulary
        self.shifter.allowed_labels = frozenset(
            " ".join(a.split()).casefold() for a in allowed_literals
        )
        shifted_real = [
            shift_trace(
                t,
                self.shifter,
                input_schema=self.input_schema,
                output_schema=self.output_schema,
                catalog=catalog,
            )
            for t in train
        ]
        shifted = [
            _alias_trace(t, aliases, catalog, self.output_schema) for t in shifted_real
        ]
        allowed = {a.strip().casefold() for a in allowed_literals}
        taint = TaintSet.from_literals(
            t
            for t in set(tainted_extra)
            | _trace_literals(traces)
            | _trace_literals_json(shifted_real)
            if t.strip().casefold() not in allowed
        )
        today_ref = str(self.shifter.shifted_today)
        narration = self.shifter.vet_text(aliases.text(self.narration))
        catalog_desc = self._wire_catalog(catalog, aliases)
        guard = LocalEgressGuard(self.egress_ledger, policy=self._policy(vocabulary))
        # Second check before the guard: no raw demonstration value may appear
        # whole in a data field of the payload. Only the literals the caller
        # declared in allowed_literals are exempt.
        raw_literals = frozenset(
            t for t in _trace_literals(traces) if t.strip().casefold() not in allowed
        )
        allowed_anchors = tuple(sorted(catalog.anchors))
        anchor_specs = tuple(
            _anchor_spec_json(catalog.anchors[a]) for a in allowed_anchors
        )
        feedback: list[str] = []
        firewall = FirewallResult(False, ("not_run",))
        code = ""
        for attempt in range(1, self.max_attempts + 1):
            payload = self._payload(
                today_ref, shifted, narration, catalog_desc, feedback
            )
            wire = canonical_json(payload)
            leaked = raw_value_leaks(payload, raw_literals, allowed)
            if leaked:
                raise RawValueEgressError(leaked)
            verdict = guard.check_and_record(payload, destination="synthesizer")
            if not verdict.allowed:
                raise EgressBlockedError(verdict)
            self.sent_payloads.append(wire)
            self.llm_calls += 1
            code = _unalias_code(extract_code(self.transport(wire)), aliases.back())
            firewall = verify_record_program_ast(
                code,
                catalog=catalog,
                input_fields=self.input_schema,
                tainted_literals=taint,
            )
            if not firewall.ok:
                feedback = [f"firewall:{v.split(':')[0]}" for v in firewall.violations]
                continue
            mismatches = self._replay_all(code, traces, held, replay)
            if not mismatches:
                # Bind the digest now, to the exact code, anchors, taint set
                # and verdict that just passed.
                verified = program_bundle_sha256(
                    code, _verified_meta(code, anchor_specs, taint, held)
                )
                return SynthesisResult(
                    code=code,
                    attempts=attempt,
                    llm_calls=self.llm_calls,
                    firewall=firewall,
                    lodo_passed=True,
                    held_out_index=held,
                    egress_entries=len(guard.read_ledger()),
                    feedback=feedback,
                    allowed_anchors=allowed_anchors,
                    taint=taint,
                    anchor_specs=anchor_specs,
                    verified_bundle_sha256=verified,
                )
            feedback = mismatches
        return SynthesisResult(
            code=code,
            attempts=self.max_attempts,
            llm_calls=self.llm_calls,
            firewall=firewall,
            lodo_passed=False,
            held_out_index=held,
            egress_entries=len(guard.read_ledger()),
            feedback=feedback,
            allowed_anchors=allowed_anchors,
            taint=taint,
            anchor_specs=anchor_specs,
        )

    def _replay_all(
        self,
        code: str,
        traces: Sequence[DemoTrace],
        held: int,
        replay: Callable[[str, DemoTrace], dict[str, Any]],
    ) -> list[str]:
        # Held-out demonstration first: that is the leave-one-out gate. The
        # training demonstrations must still pass too.
        order = [held] + [i for i in range(len(traces)) if i != held]
        out: list[str] = []
        for i in order:
            role = "held_out" if i == held else "train"
            try:
                got = replay(code, traces[i])
            except Escalation as esc:
                # A program can escalate with any text it builds, so only a
                # fixed code goes back to the synthesizer.
                code_out = (
                    esc.code if esc.code in _FEEDBACK_CODES else "REPLAY_ESCALATED"
                )
                out.append(f"replay_{role}:escalated:{code_out}")
                continue
            except _PROGRAM_CRASHES:
                # A program bug; its message may hold screen text.
                out.append(f"replay_{role}:REPLAY_ERROR")
                continue
            if not isinstance(got, Mapping):
                out.append(f"replay_{role}:REPLAY_MISMATCH")
                continue
            for key in self.output_schema:
                if got.get(key) != traces[i].output.get(key):
                    wire_key = (
                        self._aliases.name(key, "field") if self._aliases else key
                    )
                    out.append(f"replay_{role}:mismatch:{wire_key}")
        return out


#: Errors a synthesized program can raise by itself while it is replayed.
_PROGRAM_CRASHES = (
    ArithmeticError,
    AttributeError,
    LookupError,
    RuntimeError,
    TypeError,
    ValueError,
)

#: The only replay escalation codes sent back to the synthesizer; any other
#: code becomes ``REPLAY_ESCALATED``.
_FEEDBACK_CODES = frozenset(
    "REPLAY_ESCALATED REPLAY_MISMATCH REPLAY_ERROR UNSEEN_DIALOG UNSEEN_MODAL "
    "CROSS_ORIGIN ORIGIN_NOT_PINNED INTERRUPT_LOOP WRONG_RECORD STALE_PAGE "
    "STALE_CLIPBOARD WEAK_IDENTITY BAD_DATE BAD_OUTPUT LOOP_GUARD_EXCEEDED "
    "UNKNOWN_ANCHOR OPTION_MISSING WORK_BUDGET_EXCEEDED ERROR_BANNER "
    "WRITE_REJECTED PROGRAM_REJECTED STALE_DETAIL LOST_PLACE NEXT_UNKNOWN "
    "UNSETTLED".split()
)

_FEEDBACK_VOCAB = (
    "firewall replay held out train escalated mismatch syntax error module must contain "
    "only process record signature plain unbounded while use for i in loop guard max iters "
    "forbidden underscore identifier attribute unknown name ctx method anchor id dynamic missing "
    "tainted demo literal hardcoded date bytes needs constant range bound too large format call "
    "indirect nested function fields dict takes keywords double star kwargs field "
    "PROGRAM REJECTED UNSEEN MODAL INTERRUPT LOOP WRONG RECORD STALE PAGE CLIPBOARD WEAK "
    "IDENTITY BAD DATE OUTPUT GUARD EXCEEDED UNKNOWN ANCHOR OPTION "
    "builtin rebinding WORK BUDGET ERROR BANNER WRITE REJECTED augmented assign "
    "REPLAY ESCALATED MISMATCH DIALOG CROSS ORIGIN NOT PINNED held out "
    "DETAIL LOST PLACE NEXT list and detail UNSETTLED"
).split()


class RawValueEgressError(RuntimeError):
    """A payload held a raw demonstration value; nothing was sent.

    The message gives only a count: the values themselves may be PHI.
    """

    def __init__(self, count: int) -> None:
        self.count = count
        super().__init__(
            f"refused to send: {count} raw demonstration value(s) appear in the payload"
        )


#: Top-level payload fields that carry no demonstration data: the fixed
#: kernel API text, the schemas the caller declared (as wire aliases), the
#: shifted reference date and the checker's fixed codes.
_STRUCTURAL_PAYLOAD_FIELDS = frozenset(
    {"instructions", "input_schema", "output_schema", "today_ref", "checker_feedback"}
)
#: Fields of a demonstration event that name a kernel op or an anchor alias.
_STRUCTURAL_EVENT_FIELDS = frozenset({"op", "anchor"})


def _payload_data_texts(payload: Any) -> list[str]:
    """Every string (and number, as text) in the data fields of a payload:
    the narration, the anchor catalog and the demonstrations, but not the
    object keys or the structural fields above."""
    out: list[str] = []

    def walk(v: Any, section: str | None) -> None:
        if isinstance(v, Mapping):
            for k, item in v.items():
                k = str(k)
                if section is None and k in _STRUCTURAL_PAYLOAD_FIELDS:
                    continue
                if section == "demonstrations" and k in _STRUCTURAL_EVENT_FIELDS:
                    continue
                walk(item, k if section is None else section)
        elif isinstance(v, (list, tuple)):
            for item in v:
                walk(item, section)
        elif isinstance(v, str):
            out.append(v)
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out.append(json.dumps(v))

    walk(payload, None)
    return out


def raw_value_leaks(
    payload: Any, raw_literals: Iterable[str], trusted_literals: Iterable[str] = ()
) -> int:
    """How many raw values from ``raw_literals`` appear whole in ``payload``.

    ``payload`` is the decoded payload (or its JSON text). Each string in its
    data fields (the narration, the anchor catalog, the demonstrations) is
    searched for each raw value as a whole-word, case-folded match, with
    runs of white space collapsed on both sides (``Open  View`` is ``Open
    View``). Object keys and the structural fields (the kernel API text, the
    declared schemas, the reference date, checker codes, event ops and anchor
    aliases) hold no demonstration data and are not searched. A value of
    fewer than three characters is skipped, and so is one the caller
    declared in ``trusted_literals`` (``allowed_literals``: a status label
    the model may see, for example). Nothing else is exempt: a value made of
    ordinary words can still be a person's note or name.
    """
    if isinstance(payload, (str, bytes)):
        payload = json.loads(payload)
    texts = [" ".join(t.split()).casefold() for t in _payload_data_texts(payload)]
    trusted = {" ".join(str(t).split()).casefold() for t in trusted_literals}
    count = 0
    for raw in raw_literals:
        text = " ".join(str(raw).split())
        if len(text) < 3 or text.casefold() in trusted:
            continue
        pattern = re.compile(rf"(?<!\w){re.escape(text.casefold())}(?!\w)")
        if any(pattern.search(t) for t in texts):
            count += 1
    return count


def _trace_literals(traces: Sequence[DemoTrace]) -> set[str]:
    out: set[str] = set()
    for t in traces:
        out |= _trace_literals_json(t.to_json())
    return out


def _trace_literals_json(value: Any) -> set[str]:
    """Values a program must not hardcode: every string leaf of a trace and
    every number of three or more digits."""
    out: set[str] = set()

    def walk(v: Any, key: str = "") -> None:
        if key == "args" and isinstance(v, Mapping):
            # Kernel arguments are anchor ids and field names, except the
            # identity values, which come from the record or the screen.
            walk(v.get("identity") or {}, "identity")
            return
        if isinstance(v, Mapping):
            for k, item in v.items():
                walk(item, str(k))
        elif isinstance(v, list):
            for item in v:
                walk(item, key)
        elif isinstance(v, str) and key not in ("op", "anchor"):
            text = v.strip()
            if text:
                out.add(text)
                out.update(p.strip() for p in text.split(",") if len(p.strip()) >= 3)
        elif (
            isinstance(v, (int, float))
            and not isinstance(v, bool)
            and key != "index"
            and len(re.sub(r"\D", "", str(v)).lstrip("0")) >= 3
        ):
            # A numeric identifier, such as an MRN read as a number, also
            # when it arrives as a float (731942.0) or has 3+ digits (12.5).
            # A negative one is tainted signed and unsigned.
            out.update(_number_texts(v) | _number_texts(abs(v)))

    walk(value)
    return out


# ---------------------------------------------------------------------------
# Subprocess entry point: python -m openadapt.demo_synthesis run-batch
# ---------------------------------------------------------------------------


PROGRAM_META_SCHEMA = "demo_synthesis_program_meta_v2"


def _anchor_spec_json(spec: AnchorSpec) -> dict[str, Any]:
    """What a program was checked against for one anchor, exactly."""
    return {
        "anchor_id": spec.anchor_id,
        "selector": spec.selector,
        "kind": spec.kind,
        "value_type": spec.value_type,
        "columns": dict(spec.columns),
        "commits": bool(spec.commits),
        # Only when declared, so bundles saved before the field keep their
        # digest; a label added or dropped still differs.
        **(
            {"identity_labels": list(spec.identity_labels)}
            if spec.identity_labels
            else {}
        ),
    }


def _meta_path(program_path: Path) -> Path:
    return program_path.with_name(program_path.name + ".meta.json")


def program_bundle_sha256(code: str, meta: Mapping[str, Any]) -> str:
    """One digest over the code, anchors, taint digests and replay verdict."""
    bundle = {
        "program_sha256": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "anchors": meta.get("anchors"),
        "taint": meta.get("taint"),
        "verification": meta.get("verification"),
    }
    return hashlib.sha256(canonical_json(bundle).encode("utf-8")).hexdigest()


def _verified_meta(
    code: str,
    anchor_specs: Sequence[Mapping[str, Any]],
    taint: TaintSet,
    held_out_index: int,
) -> dict[str, Any]:
    """The metadata of a program that passed the firewall and the replay."""
    return {
        "schema": PROGRAM_META_SCHEMA,
        "program_sha256": hashlib.sha256(code.encode("utf-8")).hexdigest(),
        "anchors": [dict(a) for a in anchor_specs],
        "taint": taint.to_json(),
        "verification": {
            "firewall_ok": True,
            "lodo_passed": True,
            "held_out_index": held_out_index,
        },
    }


def save_program(result: SynthesisResult, program_path: str | Path) -> Path:
    """Write a verified synthesized program and what it was checked under.

    Only a program that passed the firewall and the leave-one-out replay may
    be saved, unchanged: the bundle digest of the code, anchors, taint set
    and verdict must equal ``result.verified_bundle_sha256``, which
    :meth:`TraceSynthesizer.synthesize` computed when the replay passed. The
    metadata names the demonstrated anchors with their exact selectors and
    write classification, holds the taint set as salted digests and the
    replay verdict, and binds all of it and the code with one SHA-256
    (:func:`program_bundle_sha256`). Returns its path.
    """
    if not (result.firewall.ok and result.lodo_passed):
        raise ValueError("program did not pass the firewall and leave-one-out replay")
    if result.taint is None or not result.allowed_anchors or not result.anchor_specs:
        raise ValueError("result carries no synthesis restrictions")
    path = Path(program_path)
    meta = _verified_meta(
        result.code, result.anchor_specs, result.taint, result.held_out_index
    )
    meta["bundle_sha256"] = program_bundle_sha256(result.code, meta)
    if not result.verified_bundle_sha256 or not hmac.compare_digest(
        meta["bundle_sha256"], result.verified_bundle_sha256
    ):
        raise ValueError("program changed after the leave-one-out replay passed")
    _atomic_write(path, result.code)
    meta_path = _meta_path(path)
    _atomic_write(meta_path, canonical_json(meta))
    return meta_path


def load_synthesized_program(
    program_path: str | Path,
    *,
    catalog: AnchorCatalog,
    input_fields: Iterable[str],
    meta_path: str | Path | None = None,
    expected_bundle_sha256: str | None = None,
) -> Callable[[RecordView, Any], dict[str, Any]]:
    """Compile a saved program under the same checks synthesis used.

    The bundle digest must match, the recorded replay verdict must be a
    pass, and every recorded anchor must be in ``catalog`` with the same
    selector, kind, value type, columns and write classification. Only those
    anchors are allowed and the demonstration taint set applies. Anything
    missing or different refuses the program.

    Trust boundary: the sidecar digest only shows that the code and its
    metadata belong together. Anyone who can write both files can write a
    matching pair, so a caller holding the digest from a trusted channel
    (``SynthesisResult.verified_bundle_sha256``, recorded at synthesis)
    passes it as ``expected_bundle_sha256`` and any other bundle is refused.
    """
    path = Path(program_path)
    code = path.read_text(encoding="utf-8")
    mpath = Path(meta_path) if meta_path else _meta_path(path)
    try:
        meta = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Escalation("PROGRAM_META_MISSING", "no synthesis metadata") from None
    if (
        not isinstance(meta, Mapping)
        or meta.get("schema") != PROGRAM_META_SCHEMA
        or meta.get("program_sha256")
        != hashlib.sha256(code.encode("utf-8")).hexdigest()
        or meta.get("bundle_sha256") != program_bundle_sha256(code, meta)
    ):
        raise Escalation("PROGRAM_META_MISMATCH", "metadata is for another program")
    if expected_bundle_sha256 is not None and not hmac.compare_digest(
        str(meta.get("bundle_sha256")), str(expected_bundle_sha256)
    ):
        raise Escalation("PROGRAM_META_MISMATCH", "not the pinned program bundle")
    verification = meta.get("verification") or {}
    if not (verification.get("firewall_ok") and verification.get("lodo_passed")):
        raise Escalation("PROGRAM_UNVERIFIED", "no passing replay verdict")
    recorded = meta.get("anchors") or []
    if not recorded:
        raise Escalation("PROGRAM_META_MISMATCH", "no anchors recorded")
    for anchor in recorded:
        anchor_id = str(anchor.get("anchor_id", ""))
        if anchor_id not in catalog:
            raise Escalation("PROGRAM_META_MISMATCH", "anchors not in the catalog")
        if _anchor_spec_json(catalog.spec(anchor_id)) != anchor:
            raise Escalation(
                "ANCHOR_CHANGED", "selector, write class or identity labels differ"
            )
    allowed = [str(a["anchor_id"]) for a in recorded]
    return compile_record_program(
        code,
        catalog=catalog.restricted_to(allowed),
        input_fields=input_fields,
        tainted_literals=TaintSet.from_json(meta["taint"]),
    )


def _load_signing_key(path: str) -> Any:
    from cryptography.hazmat.primitives import serialization

    return serialization.load_pem_private_key(Path(path).read_bytes(), password=None)


def run_batch_from_config(config: Mapping[str, Any]) -> BatchReport:
    """Run one batch from a JSON config. Used by the command line entry point."""
    from openadapt_flow.compiler.living_program import LivingBranchTable
    from playwright.sync_api import sync_playwright

    catalog = AnchorCatalog.from_json(json.loads(Path(config["catalog"]).read_text()))
    table = LivingBranchTable.model_validate_json(
        Path(config["branch_table"]).read_text()
    )
    input_schema = config["input_schema"]
    # The program is checked against the anchors and taint set it was
    # synthesized under; the kernel still gets the full catalog for recovery.
    program = load_synthesized_program(
        config["program"],
        catalog=catalog,
        input_fields=input_schema,
        meta_path=config.get("program_meta"),
        expected_bundle_sha256=config.get("program_bundle_sha256"),
    )
    state = InterruptState(table=table, portal_origin=catalog.portal_origin)
    lease = SharedWorkLease(
        config["lease_db"], ttl_s=float(config.get("lease_ttl_s", 5.0))
    )
    rows = read_worklist(config["worklist"])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
        page = context.new_page()
        kernel = PlaywrightAnchorKernel(page, catalog, state)
        kernel.goto(config["home_url"])
        runner = BatchQueueRunner(
            program=program,
            kernel=kernel,
            input_schema=input_schema,
            key_field=config["key_field"],
            lease=lease,
            app=config["app"],
            output_dir=config["output_dir"],
            signing_key=_load_signing_key(config["signing_key_pem"]),
            home_url=config["home_url"],
        )

        def started(key: str) -> None:
            print(f"ITEM_START {key}", flush=True)

        report = runner.run(rows, on_item_start=started)
        browser.close()
    summary = {
        "outcomes": [[o.item_key, o.status, o.escalation] for o in report.outcomes],
        "skipped_committed": report.skipped_committed,
        "missing_results": report.missing_results,
    }
    print("BATCH_DONE " + canonical_json(summary), flush=True)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m openadapt.demo_synthesis",
        allow_abbrev=False,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser(
        "run-batch",
        help="run a checked program over a worklist",
        allow_abbrev=False,
    )
    run.add_argument("--config", required=True, help="path to a JSON config")
    args = parser.parse_args(argv)
    if args.cmd == "run-batch":
        run_batch_from_config(json.loads(Path(args.config).read_text()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
