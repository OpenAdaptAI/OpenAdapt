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
import csv
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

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
INPUT_TYPES = ("label", "name", "date", "date_list")


def parse_record(row: Mapping[str, str], input_schema: Mapping[str, str]) -> RecordView:
    """Turn one CSV row into a :class:`RecordView` using the input schema."""
    fields: dict[str, Any] = {}
    for key, kind in input_schema.items():
        raw = str(row.get(key, "")).strip()
        if kind == "label":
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

_NAME_PART_RE = re.compile(r"[A-Za-z][A-Za-z']*")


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
    length. Free text becomes ``<OPAQUE_n>``.
    """

    def __init__(
        self, secret: bytes, *, today_ref: dt.date, max_weeks: int = 52
    ) -> None:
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

    # -- primitives -------------------------------------------------------
    @property
    def shifted_today(self) -> DateParam:
        return self.shift_date(self.today_ref)

    def shift_date(self, date: DateParam) -> DateParam:
        shifted = date.shift_days(self.offset_days)
        self._out_tokens.update(re.findall(r"\w+", str(shifted)))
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
        return out

    def _shift_name_part(self, role: str, text: str) -> str:
        shifted = _NAME_PART_RE.sub(
            lambda m: self._surrogate_part(role, m.group(0)), text
        )
        self._out_tokens.update(re.findall(r"\w+", shifted))
        return shifted

    def shift_name(self, name: NameParam) -> NameParam:
        self.register_name(name)
        return NameParam(
            self._shift_name_part("last", name.last),
            self._shift_name_part("first", name.first),
        )

    def register_name(self, name: NameParam) -> None:
        if name not in self._known_names:
            self._known_names.append(name)

    def shift_identifier(self, text: str) -> str:
        raw = str(text).strip()
        if not raw:
            return raw
        if raw not in self._ident_map:
            n = _hmac_int(self._secret, "ident", raw)
            digits = "".join(str((n >> (4 * i)) % 10) for i in range(len(raw)))
            out = "".join(d if c.isdigit() else c for c, d in zip(raw, digits))
            self._ident_map[raw] = out
            self._out_tokens.update(re.findall(r"\w+", out))
        return self._ident_map[raw]

    def opaque(self, text: str) -> str:
        key = hashlib.sha256(str(text).encode("utf-8")).hexdigest()
        if key not in self._opaque:
            self._opaque[key] = f"<OPAQUE_{len(self._opaque) + 1}>"
        return self._opaque[key]

    def shift_text(self, text: str) -> str:
        """Shift dates and replace registered names and identifiers in free text."""
        out = DATE_RE.sub(
            lambda m: str(self.shift_date(DateParam.parse(m.group(0)))), text
        )
        for raw, sub in sorted(self._ident_map.items(), key=lambda kv: -len(kv[0])):
            out = out.replace(raw, sub)
        for name in sorted(self._known_names, key=lambda n: -len(str(n))):
            surrogate = self.shift_name(name)
            # Full-name forms are always replaced.
            for real, fake in (
                (f"{name.last}, {name.first}", f"{surrogate.last}, {surrogate.first}"),
                (f"{name.first} {name.last}", f"{surrogate.first} {surrogate.last}"),
            ):
                out = re.sub(re.escape(real), lambda _m, f=fake: f, out, flags=re.I)
            # A lone token is replaced only when it is not an ordinary word.
            for role, part in (("last", name.last), ("first", name.first)):
                for token in _NAME_PART_RE.findall(part):
                    if token.casefold() in COLLISION_WORDS:
                        continue
                    out = re.sub(
                        rf"(?<![A-Za-z]){re.escape(token)}(?![A-Za-z])",
                        lambda m, r=role: self._surrogate_part(r, m.group(0)),
                        out,
                        flags=re.I,
                    )
        return out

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
        if kind == "label":
            text = self.shift_text(str(value))
            self._out_tokens.update(re.findall(r"\w+", text))
            return text
        return self.shift_text(str(value))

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
            "anchors": [
                {
                    "anchor_id": s.anchor_id,
                    "selector": s.selector,
                    "kind": s.kind,
                    "description": s.description,
                    "columns": dict(s.columns),
                    "value_type": s.value_type,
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
        )

    def restricted_to(self, used: Iterable[str]) -> AnchorCatalog:
        """The catalog a program is checked against: anchors seen in demos."""
        keep = set(used) | {self.home_anchor, *self.close_anchors}
        return AnchorCatalog(
            portal_origin=self.portal_origin,
            anchors={k: v for k, v in self.anchors.items() if k in keep},
            modal_selector=self.modal_selector,
            modal_text_selector=self.modal_text_selector,
            modal_option_selector=self.modal_option_selector,
            home_anchor=self.home_anchor,
            close_anchors=self.close_anchors,
        )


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
                if key.endswith("_anchor") and isinstance(val, str):
                    used.add(val)
                if key == "fields" and isinstance(val, Mapping):
                    used.update(v for v in val.values() if isinstance(v, str))
        return used

    def to_json(self) -> dict[str, Any]:
        return {"record": self.record, "events": self.events, "output": self.output}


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
        return [
            {col: fn(val, spec.columns.get(col, "text")) for col, val in row.items()}
            for row in rows or []
        ]

    def paged_items(ev: Mapping[str, Any], fn: Callable[[Any, str], Any]) -> Any:
        fields = (ev.get("args") or {}).get("fields") or {}
        out = []
        for item in ev.get("result") or []:
            shifted = {}
            for key, val in item.items():
                if key == "text":
                    kind = "free_text"
                elif key in fields:
                    kind = catalog.spec(fields[key]).value_type
                else:
                    kind = "text"
                shifted[key] = fn(val, kind)
            out.append(shifted)
        return out

    def visit(fn: Callable[[Any, str], Any]) -> dict[str, Any]:
        record = {k: fn(v, input_schema[k]) for k, v in trace.record.items()}
        events = []
        for ev in trace.events:
            out = {k: v for k, v in ev.items() if k not in ("value", "result", "args")}
            op = ev.get("op")
            if "value" in ev:
                out["value"] = fn(ev["value"], "text")
            if "args" in ev:
                args = dict(ev["args"])
                if "identity" in args:
                    args["identity"] = {
                        k: fn(v, "text") for k, v in args["identity"].items()
                    }
                out["args"] = args
            if "result" in ev:
                if op == "read_table":
                    out["result"] = table_rows(
                        ev["result"], catalog.spec(ev["anchor"]), fn
                    )
                elif op == "collect_paginated":
                    out["result"] = paged_items(ev, fn)
                elif op == "read_text":
                    out["result"] = fn(
                        ev["result"], catalog.spec(ev["anchor"]).value_type
                    )
                else:
                    out["result"] = ev["result"]
            events.append(out)
        output = walk_output(trace.output, output_schema, fn)
        return {"record": record, "events": events, "output": output}

    def register(value: Any, kind: str) -> Any:
        if kind in ("name", "identifier"):
            shifter.register(value, kind)
        return value

    visit(register)

    def shift(value: Any, kind: str) -> Any:
        if kind == "text":
            return shifter.shift_text(str(value)) if isinstance(value, str) else value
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
CTX_METHODS = CTX_ANCHOR_METHODS | {"collect_paginated", "escalate", "date"}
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
if hasattr(ast, "TryStar"):
    _FORBIDDEN_NODES = (*_FORBIDDEN_NODES, ast.TryStar)

#: Most iterations a constant loop bound may ask for.
MAX_LOOP_BOUND = 1000


@dataclass(frozen=True)
class FirewallResult:
    ok: bool
    violations: tuple[str, ...]


def _date_shaped(text: str) -> bool:
    return DATE_RE.search(text) is not None


def verify_record_program_ast(
    code: str,
    *,
    catalog: AnchorCatalog,
    input_fields: Iterable[str],
    tainted_literals: Iterable[str] = (),
) -> FirewallResult:
    """Check a synthesized ``process_record(record, ctx)`` before it may run.

    The program must be one function over the kernel in ``ctx`` and a few pure
    value methods. It may not import, raise, open files, touch dunders or any
    ``_``-prefixed name, build strings with ``.format()`` or f-strings, loop
    with ``while`` (``for i in loop_guard(max_iters=N)`` is the bounded
    form), name an anchor that is not in ``catalog``, or contain a value seen
    in a demonstration (``tainted_literals``) or any date literal. Violation
    strings never echo a literal value.
    """
    try:
        tree = ast.parse(code, mode="exec")
    except SyntaxError as exc:
        return FirewallResult(False, (f"syntax_error:line_{exc.lineno}",))

    violations: list[str] = []
    fields = frozenset(input_fields)
    tainted = {
        t.strip().casefold() for t in tainted_literals if len(str(t).strip()) >= 3
    }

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
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            local_names.add(node.id)
        elif isinstance(node, ast.arg):
            local_names.add(node.arg)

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
        elif isinstance(node, ast.keyword) and node.arg is None:
            violations.append("forbidden_syntax:double_star_kwargs")
        elif isinstance(node, ast.Constant):
            if isinstance(node.value, bytes):
                violations.append("bytes_literal")
            elif isinstance(node.value, str):
                if _date_shaped(node.value):
                    violations.append("hardcoded_date_literal")
                elif node.value.strip().casefold() in tainted:
                    violations.append("tainted_demo_literal")
            elif isinstance(node.value, int) and not isinstance(node.value, bool):
                if str(node.value) in tainted:
                    violations.append("tainted_demo_literal")
        elif isinstance(node, ast.For):
            it = node.iter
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
                    elif func.attr == "collect_paginated":
                        for kw in node.keywords:
                            if kw.arg and kw.arg.endswith("_anchor"):
                                anchor_ok(kw.value, kw.arg)
                            elif kw.arg == "fields":
                                if not isinstance(kw.value, ast.Dict):
                                    violations.append("fields_must_be_dict_literal")
                                else:
                                    for v in kw.value.values:
                                        anchor_ok(v, "fields")
                        if node.args:
                            violations.append("collect_paginated_takes_keywords_only")
                elif func.attr not in PURE_METHODS:
                    violations.append(f"forbidden_method:{func.attr}")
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


def compile_record_program(
    code: str,
    *,
    catalog: AnchorCatalog,
    input_fields: Iterable[str],
    tainted_literals: Iterable[str] = (),
) -> Callable[[RecordView, Any], dict[str, Any]]:
    """Firewall-check ``code`` and return its ``process_record``."""
    result = verify_record_program_ast(
        code,
        catalog=catalog,
        input_fields=input_fields,
        tainted_literals=tainted_literals,
    )
    if not result.ok:
        raise Escalation("PROGRAM_REJECTED", ",".join(result.violations))
    namespace: dict[str, Any] = {
        "__builtins__": dict(SAFE_BUILTINS),
        "loop_guard": loop_guard,
    }
    exec(compile(code, "<process_record>", "exec"), namespace)  # noqa: S102
    return namespace["process_record"]


# ---------------------------------------------------------------------------
# Runtime combinator 1: step_with_interrupts
# ---------------------------------------------------------------------------


@dataclass
class ModalSnapshot:
    """A dialog on screen: its words with positions, and its option labels."""

    words: list[Any]
    options: list[str]
    screenshot_png: bytes = b""

    def text(self) -> str:
        return " ".join(str(getattr(w, "text", w)) for w in self.words)


@dataclass
class InterruptRecord:
    """One dialog the runtime answered, kept locally for regression checks."""

    words: list[Any]
    options: list[str]
    chosen: str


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
            portal_origin=state.portal_origin,
        )
        if branch is None:
            raise Escalation("UNSEEN_MODAL", "no approved branch", snapshot=snap)
        count = state.fire_counts.get(branch.branch_id, 0) + 1
        state.fire_counts[branch.branch_id] = count
        if count > state.max_fires:
            raise Escalation("INTERRUPT_LOOP", branch.branch_id, snapshot=snap)
        choose(branch.chosen_option)
        state.history.append(
            InterruptRecord(list(snap.words), list(snap.options), branch.chosen_option)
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

    def page_digest(self) -> str: ...

    def read_fields(self) -> dict[str, str]: ...

    def visible_body(self) -> str: ...

    def copy_body(self, sentinel: str) -> str: ...

    def next_state(self) -> bool | None:
        """True: Next enabled. False: Next disabled. None: no Next control (scroll)."""
        ...

    def advance(self) -> None: ...

    def wait(self, seconds: float) -> None: ...


def _identity_matches(identity_text: str, expected: Mapping[str, str]) -> bool:
    tokens = set(re.findall(r"[\w'-]+", identity_text.casefold()))
    joined = " ".join(identity_text.casefold().split())
    for value in expected.values():
        val = " ".join(str(value).casefold().split())
        parts = re.findall(r"[\w'-]+", val)
        if not parts:
            return False
        if not (all(p in tokens for p in parts) or val in joined):
            return False
    return True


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
) -> list[dict[str, str]]:
    """Read every item of a paged list, one page at a time.

    On every page: the identity header must show all of ``identity`` (at
    least two fields, for example last name plus first name or MRN), or the
    run escalates ``WRONG_RECORD``. The page content digest must differ from
    the previous page's (``STALE_PAGE``). Items whose status is in
    ``skip_statuses`` are skipped. The body is copied through the clipboard
    with a sentinel written first; a copy that leaves the sentinel or does not
    equal the visible body is retried, then escalates ``STALE_CLIPBOARD``.
    The list ends when Next is disabled, or, with no Next control, when
    scrolling no longer changes the page.
    """
    expected = {k: str(v) for k, v in identity.items() if str(v).strip()}
    if len(expected) < 2:
        raise Escalation("WEAK_IDENTITY", "need at least two identity fields")
    skip = {s.casefold() for s in skip_statuses}
    items: list[dict[str, str]] = []
    prev_digest: str | None = None
    for _page in loop_guard(max_iters=max_pages + 1):
        if not _identity_matches(pager.identity_text(), expected):
            raise Escalation("WRONG_RECORD", "identity header does not match")
        if pager.is_empty():
            break
        digest = pager.page_digest()
        if digest == prev_digest:
            raise Escalation("STALE_PAGE", "page did not change")
        fields = pager.read_fields()
        status = fields.pop(status_field, "")
        if status.strip().casefold() not in skip:
            body = " ".join(pager.visible_body().split())
            text = None
            for _attempt in range(copy_retries + 1):
                copied = pager.copy_body(CLIPBOARD_SENTINEL)
                if copied != CLIPBOARD_SENTINEL and " ".join(copied.split()) == body:
                    text = copied
                    break
                pager.wait(settle_s)
            if text is None:
                raise Escalation("STALE_CLIPBOARD", "copy did not match the page")
            items.append({**fields, "text": text})
        prev_digest = digest
        state = pager.next_state()
        if state is False:
            break
        pager.advance()
        for _poll in range(settle_polls):
            if pager.page_digest() != digest:
                break
            pager.wait(settle_s)
        else:
            if state is None:
                break  # scroll mode: the page stopped moving, so the list ended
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


class PlaywrightAnchorKernel:
    """The ``ctx`` a program runs against: anchor calls on a Playwright page."""

    def __init__(
        self,
        page: Any,
        catalog: AnchorCatalog,
        interrupts: InterruptState,
        *,
        today: DateParam | None = None,
        timeout_ms: int = 5000,
        quiet_ms: int = 40,
    ) -> None:
        self.quiet_ms = quiet_ms
        self.page = page
        self.catalog = catalog
        self.interrupts = interrupts
        self.today = today or DateParam(dt.date.today())
        self.timeout_ms = timeout_ms

    # -- dialogs ------------------------------------------------------------
    def probe_modal(self) -> ModalSnapshot | None:
        from openadapt_flow.pixel_prepare_card import OcrWord

        modal = self.page.locator(self.catalog.modal_selector)
        if modal.count() == 0 or not modal.first.is_visible():
            return None
        root = modal.first
        words = []
        nodes = root.locator(
            f"{self.catalog.modal_text_selector}, {self.catalog.modal_option_selector}"
        )
        for i in range(nodes.count()):
            node = nodes.nth(i)
            text = " ".join(node.inner_text().split())
            box = node.bounding_box()
            if not text or box is None:
                continue
            words.append(
                OcrWord(
                    text=text,
                    x=int(box["x"]),
                    y=int(box["y"]),
                    width=max(1, int(box["width"])),
                    height=max(1, int(box["height"])),
                )
            )
        buttons = root.locator(self.catalog.modal_option_selector)
        options = [
            " ".join(buttons.nth(i).inner_text().split())
            for i in range(buttons.count())
        ]
        return ModalSnapshot(words=words, options=[o for o in options if o])

    def choose_modal_option(self, option: str) -> None:
        root = self.page.locator(self.catalog.modal_selector).first
        buttons = root.locator(self.catalog.modal_option_selector)
        for i in range(buttons.count()):
            if " ".join(buttons.nth(i).inner_text().split()) == option:
                buttons.nth(i).click(timeout=self.timeout_ms)
                self.settle()
                return
        raise Escalation("OPTION_MISSING", "approved option not on screen")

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

    def _step(self, action: Callable[[], Any], *, settle: bool = False) -> Any:
        def run() -> Any:
            result = action()
            if settle:
                self.settle()
            return result

        return step_with_interrupts(
            run,
            probe=self.probe_modal,
            choose=self.choose_modal_option,
            state=self.interrupts,
        )

    def _loc(self, anchor_id: str) -> Any:
        return self.page.locator(self.catalog.spec(anchor_id).selector)

    # -- kernel API -------------------------------------------------------------
    def fill(self, anchor_id: str, text: str) -> None:
        self._step(
            lambda: self._loc(anchor_id).first.fill(str(text), timeout=self.timeout_ms)
        )

    def click(self, anchor_id: str) -> None:
        self._step(
            lambda: self._loc(anchor_id).first.click(timeout=self.timeout_ms),
            settle=True,
        )

    def click_row(self, anchor_id: str, index: int) -> None:
        rows = self._loc(anchor_id).first.locator("tbody tr")
        self._step(
            lambda: rows.nth(int(index)).click(timeout=self.timeout_ms), settle=True
        )

    def read_text(self, anchor_id: str) -> str:
        return self._step(
            lambda: " ".join(self._loc(anchor_id).first.inner_text().split())
        )

    def is_visible(self, anchor_id: str) -> bool:
        def check() -> bool:
            loc = self._loc(anchor_id)
            return loc.count() > 0 and loc.first.is_visible()

        return self._step(check)

    def read_table(self, anchor_id: str) -> list[dict[str, str]]:
        def read() -> list[dict[str, str]]:
            table = self._loc(anchor_id)
            if table.count() == 0 or not table.first.is_visible():
                return []
            return table.first.evaluate(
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

        return self._step(read)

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
        return collect_paginated(pager, identity=identity, skip_statuses=skip_statuses)

    # -- session helpers (not exposed to programs) -------------------------------
    def goto(self, url: str) -> None:
        self.page.goto(url)
        self.page.wait_for_load_state()
        self.settle()

    def screenshot(self) -> bytes:
        return self.page.screenshot()


class _PlaywrightPager:
    def __init__(self, kernel: PlaywrightAnchorKernel, **anchors: Any) -> None:
        self.k = kernel
        self.a = anchors

    def _text(self, anchor_id: str) -> str:
        loc = self.k._loc(anchor_id)
        if loc.count() == 0:
            return ""
        return " ".join(loc.first.inner_text().split())

    def identity_text(self) -> str:
        return self._text(self.a["identity_anchor"])

    def is_empty(self) -> bool:
        empty = self.a.get("empty_anchor")
        if empty:
            loc = self.k._loc(empty)
            if loc.count() > 0 and loc.first.is_visible():
                return True
        loc = self.k._loc(self.a["item_anchor"])
        return loc.count() == 0 or not loc.first.is_visible()

    def page_digest(self) -> str:
        return hashlib.sha256(
            self._text(self.a["item_anchor"]).encode("utf-8")
        ).hexdigest()

    def read_fields(self) -> dict[str, str]:
        return {name: self._text(anchor) for name, anchor in self.a["fields"].items()}

    def visible_body(self) -> str:
        return self._text(self.a["body_anchor"])

    def copy_body(self, sentinel: str) -> str:
        page = self.k.page
        page.evaluate("s => navigator.clipboard.writeText(s)", sentinel)

        def click() -> None:
            # Many apps show a copy button only while the pointer is over the
            # text, so point at the text first, as a person would.
            self.k._loc(self.a["body_anchor"]).first.hover(timeout=self.k.timeout_ms)
            self.k._loc(self.a["copy_anchor"]).first.click(timeout=self.k.timeout_ms)

        self.k._step(click, settle=True)
        return str(page.evaluate("() => navigator.clipboard.readText()"))

    def next_state(self) -> bool | None:
        loc = self.k._loc(self.a["next_anchor"])
        if loc.count() == 0:
            return None
        return bool(loc.first.is_enabled())

    def advance(self) -> None:
        loc = self.k._loc(self.a["next_anchor"])
        if loc.count() == 0:
            self.k.page.mouse.wheel(0, 600)
        else:
            self.k._step(
                lambda: loc.first.click(timeout=self.k.timeout_ms), settle=True
            )

    def wait(self, seconds: float) -> None:
        self.k.page.wait_for_timeout(int(seconds * 1000))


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
        kernel.clear_interrupts()
        home = kernel.page.locator(cat.spec(cat.home_anchor).selector)
        if home.count() > 0 and home.first.is_visible():
            return
        for anchor in cat.close_anchors:
            loc = kernel.page.locator(cat.spec(anchor).selector)
            if loc.count() > 0 and loc.first.is_visible():
                kernel.click(anchor)
                break
        else:
            if home_url and attempt % 3 == 2:
                kernel.goto(home_url)
            else:
                kernel.page.wait_for_timeout(100)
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
            portal_origin=self.state.portal_origin,
            field_label=self.field_label,
            ocr_fn=lambda _png: snapshot.words,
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
                snapshot.words, snapshot.options, resolution.chosen_option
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
                portal_origin=self.state.portal_origin,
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
    crystallizations: int = 0
    llm_calls: int = 0
    halts: list[dict[str, Any]] = field(default_factory=list)


def read_worklist(path: str | Path) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as fh:
        return [dict(row) for row in csv.DictReader(fh)]


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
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

    def _wrapped(
        self, record: RecordView, holder: dict[str, Any]
    ) -> Callable[[str], Any]:
        from openadapt.wrap_sdk import wrap

        def extract(item_key: str) -> dict[str, Any]:
            output = self.program(record, self.kernel)
            if not isinstance(output, Mapping):
                raise Escalation("BAD_OUTPUT", "program must return a dict")
            holder["output"] = {
                self.key_field: getattr(record, self.key_field),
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

        def check(summary: Mapping[str, Any]) -> bool:
            # Same-screen check a careful operator would make: the program
            # finished on a screen with no open dialog and returned a status.
            return bool(summary.get("status")) and self.kernel.probe_modal() is None

        # The program only reads, so repeating it after an interrupted attempt
        # cannot duplicate anything; uncertain-retry blocking is off for that
        # reason alone.
        return wrap(
            extract,
            check=check,
            checked_how="same_screen",
            identity_keys=("item_key",),
            signing_key=self.signing_key,
            ledger=self.output_dir / "wrap-ledger.json",
            block_uncertain_retries=False,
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
        for row in rows:
            record = parse_record(row, self.input_schema)
            key = canonical_item_key(getattr(record, self.key_field))
            recover_home_state(self.kernel, home_url=self.home_url)
            claim = self._claim(key)
            if claim.decision is ClaimDecision.SKIP_COMMITTED:
                report.skipped_committed.append(key)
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

    def _run_item(
        self, record: RecordView, key: str, claim: Any, report: BatchReport
    ) -> ItemOutcome:
        attempts = 0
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
                    result = self._wrapped(record, holder)(key)
                except Escalation as esc:
                    report.halts.append(
                        {"item_key": key, "code": esc.code, "attempt": attempts}
                    )
                    if esc.code == "UNSEEN_MODAL" and self.crystallizer is not None:
                        try:
                            snap: ModalSnapshot = esc.snapshot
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
                    self.lease.release(claim, note="check_failed")
                    return ItemOutcome(
                        key, "CHECK_FAILED", receipt=receipt, attempts=attempts
                    )
                safe = re.sub(r"[^\w.-]", "_", key)
                _atomic_write(
                    self.results_dir / f"{safe}.json", canonical_json(holder["output"])
                )
                _atomic_write(
                    self.receipts_dir / f"{safe}.json", canonical_json(receipt)
                )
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


def assemble_output(output_dir: str | Path, keys: Sequence[str]) -> str:
    """Join per-item results into JSONL in worklist order."""
    lines = []
    results = Path(output_dir) / "results"
    for key in keys:
        safe = re.sub(r"[^\w.-]", "_", canonical_item_key(key))
        path = results / f"{safe}.json"
        if path.exists():
            lines.append(path.read_text(encoding="utf-8"))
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
Call collect_paginated with the same keyword arguments the demonstrations
show, and pass its result through unchanged.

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


class TraceSynthesizer:
    """Write ``process_record`` from shifted demonstrations and check it.

    Only zero-PHI material goes out: shifted traces, narration, schemas, the
    anchor catalog description and the kernel API text. The payload is
    inspected by ``LocalEgressGuard`` and the exact bytes approved are the
    bytes sent. The allowlist is the guard's default vocabulary plus the
    fixed instructions, narration, catalog and schema text, plus the tokens
    the shifter itself produced. Real values are never added to it.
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
        self.narration = narration
        self.max_attempts = max_attempts
        self.llm_calls = 0
        self.sent_payloads: list[str] = []

    def _payload(
        self,
        today_ref: str,
        shifted: list[dict[str, Any]],
        catalog: AnchorCatalog,
        feedback: list[str],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "instructions": KERNEL_API_DOC,
            "narration": self.narration,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "anchor_catalog": catalog.describe(),
            "today_ref": today_ref,
            "demonstrations": shifted,
        }
        if feedback:
            payload["checker_feedback"] = feedback
        return payload

    def _policy(self, static_parts: Any) -> Any:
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
        return EgressPolicy(
            extra_allowed_tokens=frozenset(
                declared | {t.lower() for t in self.shifter.output_vocabulary()}
            )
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
        held = held_out_index % len(traces)
        train = [t for i, t in enumerate(traces) if i != held]
        used: set[str] = set()
        for t in traces:
            used |= t.anchors_used()
        catalog = self.catalog.restricted_to(used)
        shifted = [
            shift_trace(
                t,
                self.shifter,
                input_schema=self.input_schema,
                output_schema=self.output_schema,
                catalog=catalog,
            )
            for t in train
        ]
        allowed = {a.strip().casefold() for a in allowed_literals}
        tainted = {
            t
            for t in set(tainted_extra)
            | _trace_literals(traces)
            | _trace_literals_json(shifted)
            if t.strip().casefold() not in allowed
        }
        today_ref = str(self.shifter.shifted_today)
        static_parts = (
            {
                "i": KERNEL_API_DOC,
                "n": self.narration,
                "s": [self.input_schema, self.output_schema],
                "c": catalog.describe(),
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
                    "OPAQUE",
                ],
                "fb": list(_FEEDBACK_VOCAB),
            },
        )
        guard = LocalEgressGuard(self.egress_ledger, policy=self._policy(static_parts))
        feedback: list[str] = []
        firewall = FirewallResult(False, ("not_run",))
        code = ""
        for attempt in range(1, self.max_attempts + 1):
            payload = self._payload(today_ref, shifted, catalog, feedback)
            wire = canonical_json(payload)
            verdict = guard.check_and_record(payload, destination="synthesizer")
            if not verdict.allowed:
                raise EgressBlockedError(verdict)
            self.sent_payloads.append(wire)
            self.llm_calls += 1
            code = extract_code(self.transport(wire))
            firewall = verify_record_program_ast(
                code,
                catalog=catalog,
                input_fields=self.input_schema,
                tainted_literals=tainted,
            )
            if not firewall.ok:
                feedback = [f"firewall:{v.split(':')[0]}" for v in firewall.violations]
                continue
            mismatches = self._replay_all(code, traces, held, replay)
            if not mismatches:
                return SynthesisResult(
                    code=code,
                    attempts=attempt,
                    llm_calls=self.llm_calls,
                    firewall=firewall,
                    lodo_passed=True,
                    held_out_index=held,
                    egress_entries=len(guard.read_ledger()),
                    feedback=feedback,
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
                out.append(f"replay_{role}:escalated:{esc.code}")
                continue
            for key in self.output_schema:
                if got.get(key) != traces[i].output.get(key):
                    out.append(f"replay_{role}:mismatch:{key}")
        return out


_FEEDBACK_VOCAB = (
    "firewall replay held_out train escalated mismatch syntax error module must contain "
    "only process record signature plain unbounded while use for i in loop guard max iters "
    "forbidden underscore identifier attribute unknown name ctx method anchor id dynamic missing "
    "tainted demo literal hardcoded date bytes needs constant range bound too large format call "
    "indirect nested function fields dict takes keywords double star kwargs field "
    "PROGRAM REJECTED UNSEEN MODAL INTERRUPT LOOP WRONG RECORD STALE PAGE CLIPBOARD WEAK "
    "IDENTITY BAD DATE OUTPUT GUARD EXCEEDED UNKNOWN ANCHOR OPTION"
).split()


def _trace_literals(traces: Sequence[DemoTrace]) -> set[str]:
    out: set[str] = set()
    for t in traces:
        out |= _trace_literals_json(t.to_json())
    return out


def _trace_literals_json(value: Any) -> set[str]:
    """Values a program must not hardcode: every string leaf of a trace."""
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

    walk(value)
    return out


# ---------------------------------------------------------------------------
# Subprocess entry point: python -m openadapt.demo_synthesis run-batch
# ---------------------------------------------------------------------------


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
    program = compile_record_program(
        Path(config["program"]).read_text(),
        catalog=catalog,
        input_fields=input_schema,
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
    }
    print("BATCH_DONE " + canonical_json(summary), flush=True)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m openadapt.demo_synthesis")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run-batch", help="run a checked program over a worklist")
    run.add_argument("--config", required=True, help="path to a JSON config")
    args = parser.parse_args(argv)
    if args.cmd == "run-batch":
        run_batch_from_config(json.loads(Path(args.config).read_text()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
