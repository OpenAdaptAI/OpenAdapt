"""Build a record check from the reads the app made, and fault-test it.

``openadapt-flow scaffold-verifier`` used to write a draft that checked nothing
until a person filled it in. This module fills it in from evidence the
recording already holds, then tries to break it before anyone reviews it.

1. **Find the read.** After the save, the app reads the saved record back to
   show it: a REST, FHIR or XHR ``GET``. Those reads are in the recording's
   network capture (``network.jsonl``, the ``openadapt.network-capture/1``
   format ``record --capture-network`` writes). A database read path
   (``--db``) or an existing verifier section (``--verifier``) works too. The
   read chosen is the one that returns a record holding the recorded
   parameter values.
2. **Fill in the check.** The check reads that path, expects exactly one new
   record with the recorded values (bound to run parameters, so each run is
   checked against its own values), and must not lose or change a record that
   was there before. With a database read path, every other table gets a
   guard: no row added, changed or removed. Write targets nothing covers, and
   tables that could not be read, are listed and keep the check a draft.
3. **Prove it.** The check is judged against the fault classes of
   ``benchmark/effect_e2e`` applied to the recorded records (nothing saved, a
   field dropped, saved twice, saved on the wrong record, another record of
   the same subject destroyed, a stray write elsewhere), plus another record
   changed or deleted. Every generated read is built, and a database read is
   run, so a read that can't work is caught too. On a local fixture (the
   effect_e2e record service) the check also runs end to end through the
   replayer (:mod:`openadapt_flow.record_check_proof`). A check that misses
   any fault, or stops the clean save, is written as a draft with the misses
   listed.
4. **A person approves.** Every effect carries
   ``needs_operator_confirmation: true``; ``verify-run`` and ``qualify``
   refuse the file until a person removes those lines.

Reads whose records carry an ``id`` get a second, content read
(``<name>.content``, ``records_drop_fields: [id]``): the id read counts new
records, so a stray row identical to an existing one still counts; the content
read sees a record whose id stayed the same but whose fields changed.

No model calls, nothing sent anywhere. The only network read is the optional
``--verifier`` read of the system of record the operator named.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional
from urllib.parse import parse_qsl, quote, urlsplit

from openadapt_flow import sealed_set as _sealed
from openadapt_flow.capture_bodies import response_hidden
from openadapt_flow.runtime.effects._common import judge_records
from openadapt_flow.runtime.effects.effect import (
    Effect,
    EffectKind,
    EffectState,
    ValueExpr,
    Verdict,
    stable_id,
)
from openadapt_flow.runtime.effects.sql import read_cell
from openadapt_flow.runtime.effects.surfaces import surface_probe

if TYPE_CHECKING:
    from openadapt_flow.rest_setup import RestReadContext, RestReadSetup
    from openadapt_flow.scaffold_verifier import VerifierGeneration

#: The network capture ``record --capture-network`` writes. Read here without
#: importing the recorder side, so the format has one owner
#: (``docs/NETWORK_CAPTURE.md``).
NETWORK_FILE = "network.jsonl"
NETWORK_SCHEMA = "openadapt.network-capture/1"

PROPOSED_NAME = "record_check.proposed.yaml"
PROOF_NAME = "record_check.proof.json"
PROOF_SCHEMA = "openadapt.record-check-proof/v1"

#: Largest table ``--db`` scans for the saved row.
MAX_SCAN_ROWS = 20000

#: The content twin of a read whose records carry an ``id``.
CONTENT_SUFFIX = ".content"
#: A selector no record matches: with ``forbid_collateral_loss`` it makes
#: every record that was there before a record that must still be there.
_NO_RECORD = {"_openadapt_no_such_field": ValueExpr(literal="-")}

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_LIST_KEYS = ("records", "data", "items", "results", "entries", "rows")
_SESSION_VALUE = re.compile(r"<session:[^>]*>|<secret>")
_PLAIN_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
#: A URL path segment that looks like it names one record (an MRN, a numeric
#: id, a UUID), as opposed to a resource or version name (``api``, ``R4``).
_RECORD_SEGMENT = re.compile(r"\d{3,}|^[0-9a-fA-F]{8,}$|^[0-9a-fA-F-]{16,}$")


class SynthesisError(ValueError):
    """The inputs hold nothing a record check can be built from."""


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def load_network(recording_dir: Path) -> list[dict[str, Any]]:
    """The capture's request lines; an absent file is an empty capture."""

    path = Path(recording_dir) / NETWORK_FILE
    if not _sealed.is_file(path):
        return []
    try:
        rows = [
            json.loads(line)
            for line in _sealed.read_text(path).splitlines()
            if line.strip()
        ]
    except (OSError, ValueError) as exc:
        raise SynthesisError(f"{path} could not be read: {exc}") from exc
    if (
        not rows
        or not isinstance(rows[0], dict)
        or rows[0].get("schema") != NETWORK_SCHEMA
    ):
        raise SynthesisError(f"{path} is not a {NETWORK_SCHEMA} capture")
    return [row for row in rows[1:] if isinstance(row, dict)]


def recorded_params(recording_dir: Path) -> dict[str, str]:
    """The demonstration's parameter values from ``meta.json``."""

    try:
        meta = json.loads(_sealed.read_text(Path(recording_dir) / "meta.json"))
    except _sealed.SealedSetError:
        raise
    except (OSError, ValueError):
        return {}
    params = meta.get("params") if isinstance(meta, dict) else None
    if not isinstance(params, dict):
        return {}
    return {
        str(name): str(value)
        for name, value in params.items()
        if value is not None and str(value).strip()
    }


def param_lookup(params: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """Recorded value -> parameter name; values two parameters share are skipped."""

    owners: dict[str, list[str]] = {}
    for name, value in params.items():
        owners.setdefault(str(value), []).append(name)
    lookup = {value: names[0] for value, names in owners.items() if len(names) == 1}
    notes = [
        f"parameters {', '.join(sorted(names))} share one value, so neither is checked"
        for names in owners.values()
        if len(names) > 1
    ]
    return lookup, notes


def _identity_like(value: str) -> bool:
    """A short single-token value (an id, a name), not free text."""

    return bool(value) and len(value) <= 64 and not any(ch.isspace() for ch in value)


def _t(line: Mapping[str, Any]) -> float:
    value = line.get("t")
    return float(value) if isinstance(value, (int, float)) else 0.0


# ---------------------------------------------------------------------------
# The check being built
# ---------------------------------------------------------------------------


@dataclass
class Surface:
    """One read the check makes, and what it saw while recording."""

    name: str
    #: The read's ``effects`` settings (a ``deployment.yaml`` ``effects:``).
    config: dict[str, Any]
    #: Records the read returns after the save, in the shape the check sees.
    after: list[dict[str, Any]]
    #: Records before the save; derived (after minus the saved record) when
    #: no read before the save was recorded.
    before: list[dict[str, Any]]
    before_recorded: bool
    #: Where the read came from, for the person reviewing it (no values).
    source: str
    #: The record the save wrote, when this surface holds it.
    target: Optional[dict[str, Any]] = None
    #: Record field -> parameter name, for fields equal to a recorded value.
    bound: dict[str, str] = field(default_factory=dict)
    #: Record field -> value the save sent that is not a parameter.
    constants: dict[str, str] = field(default_factory=dict)
    #: Parameters the read itself is scoped by (a URL path or query value, a
    #: SQL ``WHERE``): a record saved under another value is not returned.
    scope: list[str] = field(default_factory=list)
    #: For a REST read: why one response was observed to hold the whole
    #: collection (:func:`observed_completeness`), or ``None``.
    observed_complete: Optional[str] = None
    #: For a REST read: why completeness was NOT observed (paging fields, a
    #: truncated body, a record the read lost). Empty when it was observed.
    incomplete: list[str] = field(default_factory=list)
    #: ``"declared"`` (a person said so), ``"observed"`` or ``None``: the
    #: basis on which the generated read carries ``records_complete: true``.
    complete_basis: Optional[str] = None
    #: The request or response says it is one page (see :func:`_paging_signs`).
    paged: bool = False
    #: The read returns the whole store, not one collection (a covering read
    #: found by :func:`openadapt_flow.read_discovery.cover`): a row written
    #: anywhere in the store shows up here, so the save may add exactly one.
    store_wide: bool = False

    @property
    def is_target(self) -> bool:
        return self.target is not None

    @property
    def has_ids(self) -> bool:
        return any("id" in record for record in self.after + self.before)

    @property
    def content_name(self) -> str:
        return self.name + CONTENT_SUFFIX


@dataclass
class ReadSearch:
    """What the search for the read found, including what it rejected."""

    surfaces: list[Surface] = field(default_factory=list)
    write_requests: list[dict[str, Any]] = field(default_factory=list)
    save_t: Optional[float] = None
    notes: list[str] = field(default_factory=list)
    #: Write targets and tables the check does not read (plain sentences).
    #: Any entry keeps the check a draft.
    uncovered: list[str] = field(default_factory=list)
    #: Reads that would not work as generated. Any entry keeps it a draft.
    problems: list[str] = field(default_factory=list)
    #: The capture header says raw bodies: no write or read is minimized.
    raw_capture: bool = False
    #: True when every table the save could touch is read (a database path),
    #: or a person declared the read complete (``--complete-read``).
    closed_world: bool = False
    #: ``"database"`` (every table read) or ``"declared"`` (a person said so).
    closed_world_basis: Optional[str] = None
    #: Surface names in use, across every source.
    taken: set[str] = field(default_factory=set)
    #: Detached learning observations; never a reader authorization or admission.
    rest_setup_observations: list[dict[str, Any]] = field(default_factory=list)
    #: What read-path discovery (:mod:`openadapt_flow.read_discovery`) probed
    #: and concluded, when it ran; recorded in the proof.
    read_discovery: Optional[dict[str, Any]] = None
    rest_read_contexts: dict[str, RestReadContext] = field(
        default_factory=dict, repr=False
    )


# -- network capture ---------------------------------------------------------


def _json_body(line: Mapping[str, Any]) -> Any:
    text = line.get("response_text")
    if not isinstance(text, str) or not text.strip():
        return None
    if line.get("response_truncated"):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _flat(
    node: Any, prefix: str = "", *, excluded_values: Iterable[str] = ()
) -> dict[str, Any]:
    """Scalar paths, selecting repeated objects by unique exact discriminators.

    Single-item lists retain their existing unfiltered paths. A repeated list
    without a representable discriminator contributes no bindings. Recorded
    inputs and the selected leaf itself cannot be used to select that leaf.
    Filters keep the reader's existing scalar-string comparison policy.
    """

    from openadapt_flow.runtime.effects.fhir import extract_path, filter_matches

    excluded = {str(value) for value in excluded_values}

    def scalar(value: Any) -> bool:
        return isinstance(value, (str, bool, int, float)) and not (
            isinstance(value, float) and not math.isfinite(value)
        )

    def named(key: Any) -> bool:
        return isinstance(key, str) and bool(key) and not any(c in key for c in ".[]")

    def selectors(item: dict[str, Any], path: str = "") -> Iterable[tuple[str, str]]:
        for key in sorted(key for key in item if named(key)):
            value = item[key]
            if "=" in key or key.endswith("^"):
                continue
            dotted = f"{path}.{key}" if path else key
            if isinstance(value, dict):
                yield from selectors(value, dotted)
            elif (
                isinstance(value, list)
                and len(value) == 1
                and isinstance(value[0], dict)
            ):
                yield from selectors(value[0], dotted)
            elif scalar(value):
                text = str(value)
                if (
                    text
                    and text not in excluded
                    and not ("/" in text and text.rsplit("/", 1)[1] in excluded)
                    and not _SESSION_VALUE.search(text)
                    and not any(c in text for c in "[]\r\n")
                ):
                    yield dotted, text

    def walk(current: Any, path: str) -> Iterable[tuple[str, Any]]:
        if isinstance(current, dict):
            for key, value in current.items():
                if not named(key):
                    continue
                dotted = f"{path}.{key}" if path else key
                if isinstance(value, (dict, list)):
                    yield from walk(value, dotted)
                elif scalar(value):
                    yield dotted, value
        elif isinstance(current, list) and current:
            if len(current) == 1:
                yield from walk(current[0], path)
            elif path and all(isinstance(item, dict) for item in current):
                for item in current:
                    candidates = [
                        (key, text)
                        for key, text in selectors(item)
                        if sum(
                            filter_matches(other, (key, text, False))
                            for other in current
                        )
                        == 1
                    ]
                    for tail, value in walk(item, ""):
                        choice = next(
                            (
                                (key, text)
                                for key, text in candidates
                                if text != str(value)
                            ),
                            None,
                        )
                        if choice is not None:
                            key, text = choice
                            yield f"{path}[{key}={text}].{tail}", value

    out: dict[str, Any] = {}
    for path, value in walk(node, "_root"):
        observed = extract_path({"_root": node}, path)
        if type(observed) is not type(value) or observed != value:
            continue
        tail = path[len("_root") :]
        if tail.startswith("."):
            out[f"{prefix}{tail}" if prefix else tail[1:]] = value
        elif prefix:
            out[f"{prefix}{tail}"] = value
    return out


@dataclass
class _Listing:
    kind: str  # "rest" | "fhir"
    records_key: Optional[str]
    resources: list[dict[str, Any]]
    resource_type: Optional[str] = None


def _listings(body: Any) -> list[_Listing]:
    """The record lists a JSON response holds, in a shape a check can read."""

    if isinstance(body, dict) and body.get("resourceType") == "Bundle":
        resources: list[dict[str, Any]] = [
            entry["resource"]
            for entry in body.get("entry") or []
            if isinstance(entry, dict) and isinstance(entry.get("resource"), dict)
        ]
        types = {res.get("resourceType") for res in resources}
        resource_type = next(iter(types)) if len(types) == 1 else None
        return [_Listing("fhir", None, resources, resource_type)]
    if isinstance(body, list):
        records = [item for item in body if isinstance(item, dict)]
        return [_Listing("rest", None, records)] if records else []
    if isinstance(body, dict):
        found = []
        keys = sorted(
            body,
            key=lambda k: (
                k not in _LIST_KEYS,
                _LIST_KEYS.index(k) if k in _LIST_KEYS else 0,
            ),
        )
        for key in keys:
            value = body[key]
            if isinstance(value, list) and any(isinstance(v, dict) for v in value):
                found.append(
                    _Listing(
                        "rest", str(key), [v for v in value if isinstance(v, dict)]
                    )
                )
        return found
    return []


def _bind_fields(
    flat: Mapping[str, Any], lookup: Mapping[str, str]
) -> tuple[dict[str, str], dict[str, str]]:
    """``(exact, reference)``: fields equal to a recorded value, and FHIR
    references (``Patient/<value>``) that end in one. Scalars retain their
    string representation, including whitespace; this is not typed equality.
    """

    exact: dict[str, str] = {}
    reference: dict[str, str] = {}
    for path, value in flat.items():
        if isinstance(value, bool):
            continue
        text = str(value)
        if text in lookup:
            exact[path] = lookup[text]
        elif "/" in text and text.rsplit("/", 1)[1] in lookup:
            reference[path] = lookup[text.rsplit("/", 1)[1]]
    # Competing repeated leaves do not establish which field the input names.
    paths: dict[str, list[str]] = {}
    for path, param in {**exact, **reference}.items():
        paths.setdefault(param, []).append(path)
    ambiguous = {
        param
        for param, matches in paths.items()
        if len(matches) > 1 and any("[" in path for path in matches)
    }
    return (
        {path: param for path, param in exact.items() if param not in ambiguous},
        {path: param for path, param in reference.items() if param not in ambiguous},
    )


def _unique_name(raw: str, taken: set[str]) -> str:
    name = re.sub(r"[^A-Za-z0-9_]", "_", raw.replace(".", "_")).strip("_") or "records"
    base, n = name, 2
    while name in taken or name + CONTENT_SUFFIX in taken:
        name, n = f"{base}_{n}", n + 1
    taken.add(name)
    taken.add(name + CONTENT_SUFFIX)
    return name


def _field_name(path: str, taken: set[str]) -> str:
    name = re.sub(r"[^A-Za-z0-9_]", "_", path.replace(".", "_")) or "field"
    base, n = name, 2
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    taken.add(name)
    return name


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


@dataclass
class _Templated:
    #: The path with recorded values as ``{param}`` placeholders, braces in
    #: literal segments doubled only when a placeholder makes it a template.
    path: str
    path_params: list[str]
    literal_query: list[tuple[str, str]]
    bound_query: dict[str, str]
    #: The path for names and messages: placeholders kept, any segment that
    #: looks like a record id replaced by ``*``.
    safe: str
    #: Literal segments that look like one record's id (a frozen value).
    pinned: int


def _templated(url: str, lookup: Mapping[str, str]) -> _Templated:
    parts = urlsplit(url)
    raw = parts.path.split("/")
    bound = [lookup.get(segment) if segment else None for segment in raw]
    templated = any(bound)
    segments: list[str] = []
    safe: list[str] = []
    pinned = 0
    for segment, name in zip(raw, bound):
        if name:
            segments.append("{" + name + "}")
            safe.append("{" + name + "}")
            continue
        segments.append(
            segment.replace("{", "{{").replace("}", "}}") if templated else segment
        )
        if _RECORD_SEGMENT.search(segment):
            pinned += 1
            safe.append("*")
        else:
            safe.append(re.sub(r"[^A-Za-z0-9_.-]", "_", segment))
    literal_query: list[tuple[str, str]] = []
    bound_query: dict[str, str] = {}
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        name = lookup.get(value)
        if name:
            bound_query[key] = name
        else:
            literal_query.append((key, value))
    return _Templated(
        path="/".join(segments),
        path_params=sorted({n for n in bound if n}),
        literal_query=literal_query,
        bound_query=bound_query,
        safe="/".join(safe),
        pinned=pinned,
    )


def _write_values(
    line: Mapping[str, Any], *, excluded_values: Iterable[str] = ()
) -> dict[str, str]:
    """Field -> value the write sent (form or JSON body).

    A minimized capture's body gives its kept fields only
    (:mod:`openadapt_flow.capture_bodies`); :func:`_write_unseen` says what
    it withheld. Callers must not read a missing field as "not sent".
    """

    from openadapt_flow.capture_bodies import CaptureBodyRefused, request_body

    values: dict[str, str] = {}
    try:
        seen = request_body(line)
    except CaptureBodyRefused:
        seen = None
    for pair in (seen.form if seen is not None else None) or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            values[str(pair[0])] = str(pair[1])
    body = seen.text if seen is not None else None
    if isinstance(body, str) and body.strip():
        try:
            parsed = json.loads(body)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            for key, value in _flat(parsed, excluded_values=excluded_values).items():
                values[key] = str(value)
    for key, value in parse_qsl(urlsplit(str(line.get("url") or "")).query):
        values.setdefault(key, value)
    return values


def _write_unreadable(
    line: Mapping[str, Any], *, raw_capture: bool = False
) -> Optional[str]:
    """Why the capture kept nothing of this write's body to read, or None.

    None for a raw capture, and for a binary body no raw capture reads
    either.
    """

    from openadapt_flow.capture_bodies import (
        CaptureBodyRefused,
        request_body,
        request_hidden,
    )

    if not request_hidden(line, raw_capture=raw_capture):
        return None
    try:
        request_body(line, what=f"{line.get('method')} request")
    except CaptureBodyRefused as exc:
        return f"{exc.why}; record with --capture-network-bodies raw"
    return None


def _write_unseen(
    line: Mapping[str, Any], *, raw_capture: bool = False
) -> Optional[str]:
    """Why the capture doesn't show everything this write sent, or None:
    its body is unreadable (:func:`_write_unreadable`) or fields of it were
    withheld."""

    from openadapt_flow.capture_bodies import (
        RECORD_HINT,
        request_body,
        request_hidden,
    )

    unreadable = _write_unreadable(line, raw_capture=raw_capture)
    if unreadable or not request_hidden(line, raw_capture=raw_capture):
        return unreadable
    what = f"{line.get('method')} request"
    seen = request_body(line, what=what)
    if seen.withheld_all:
        return (
            f"the capture withheld the {what}'s "
            f"{', '.join(seen.withheld_all)}; {RECORD_HINT}"
        )
    return None


def _save_event_times(recording_dir: Path) -> tuple[Optional[float], Optional[float]]:
    """``(save, previous)``: the last write-shaped step's ``t`` and the ``t``
    of the event before it."""

    from openadapt_flow.scaffold_verifier import candidates_from_recording

    times: dict[int, float] = {}
    events_path = Path(recording_dir) / "events.jsonl"
    if not _sealed.is_file(events_path):
        return None, None
    for index, line in enumerate(_sealed.read_text(events_path).splitlines()):
        try:
            event = json.loads(line) if line.strip() else {}
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("t"), (int, float)):
            times[index] = float(event["t"])
    try:
        candidates = candidates_from_recording(Path(recording_dir))
    except SystemExit:
        candidates = []
    indices = [
        int(c.step_id.split("_")[1])
        for c in candidates
        if int(c.step_id.split("_")[1]) in times
    ]
    if not indices:
        return None, None
    save = max(indices)
    earlier = [times[i] for i in times if i < save]
    return times[save], (max(earlier) if earlier else None)


def _accepted(line: Mapping[str, Any]) -> bool:
    """A write the server accepted: 2xx, or a redirect after a form post."""

    status = line.get("status")
    return isinstance(status, int) and 200 <= status < 400 and not line.get("failed")


def _ok(line: Mapping[str, Any]) -> bool:
    status = line.get("status")
    return isinstance(status, int) and 200 <= status < 300 and not line.get("failed")


def save_window(
    recording_dir: Path, network: list[dict[str, Any]]
) -> tuple[Optional[float], Optional[float], list[dict[str, Any]]]:
    """``(first, last, writes)``: the save's accepted write requests.

    An event's ``t`` is stamped after the screen settles, so the save's own
    requests come BEFORE the Save step's ``t``: the window runs from the
    previous event to the Save step. A write stamped after the Save step (a
    slow settle on the recorder's side) is taken when the window is empty.
    With no write request, the Save step's ``t`` is the only time there is.
    """

    event_t, previous_t = _save_event_times(recording_dir)
    writes = sorted(
        (
            line
            for line in network
            if str(line.get("method") or "").upper() in _WRITE_METHODS
            and _accepted(line)
        ),
        key=_t,
    )
    if not writes:
        return event_t, event_t, []
    low = previous_t if previous_t is not None else float("-inf")
    high = event_t if event_t is not None else float("inf")
    chosen = [w for w in writes if low < _t(w) <= high]
    if not chosen:
        later = [w for w in writes if _t(w) > low]
        chosen = later[:1] if later else writes[-1:]
    return _t(chosen[0]), _t(chosen[-1]), chosen


#: Query parameters that select one page of a collection.
_PAGING_QUERY = frozenset(
    {
        "page",
        "pagenumber",
        "page_number",
        "per_page",
        "perpage",
        "page_size",
        "pagesize",
        "limit",
        "offset",
        "cursor",
        "after",
        "before",
        "start",
        "skip",
        "top",
        "$top",
        "$skip",
        "_count",
        "_offset",
        "page_token",
        "pagetoken",
        "max_results",
        "maxresults",
    }
)
#: Body fields that say there is more than this response holds.
_PAGING_BODY = frozenset(
    {
        "next",
        "next_page",
        "nextpage",
        "next_url",
        "nexturl",
        "next_link",
        "nextlink",
        "@odata.nextlink",
        "next_page_token",
        "nextpagetoken",
        "next_cursor",
        "nextcursor",
        "cursor",
        "has_more",
        "hasmore",
        "more",
        "page",
        "pages",
        "page_count",
        "pagecount",
        "page_size",
        "pagesize",
        "per_page",
        "perpage",
        "limit",
        "offset",
        "truncated",
    }
)
#: Body fields that state how many records the server holds.
_TOTAL_BODY = frozenset({"total", "total_count", "totalcount", "count", "totalsize"})
_NESTED_PAGING_CONTAINERS = frozenset(
    {"paging", "pagination", "meta", "_links", "links"}
)
_LINK_NEXT_RE = re.compile(r';\s*rel\s*=\s*"?next"?(?:\s*;|\s*,|\s*$)', re.IGNORECASE)
_CONTENT_RANGE_TOTAL_RE = re.compile(r"/(\d+|\*)\s*$")
#: A response holding exactly this many records may be a server's default page.
#: Completeness is never inferred from length; this only refuses it.
_PAGE_SIZES = frozenset({10, 12, 15, 20, 24, 25, 30, 40, 50, 100, 200, 250, 500, 1000})


def _scan_paging_mapping(
    mapping: Mapping[str, Any],
    *,
    records: Any,
    records_key: Optional[str],
    prefix: str,
    signs: list[str],
) -> None:
    for key, value in mapping.items():
        low = str(key).lower()
        if not prefix and key == records_key:
            continue
        label = f"{prefix}.{key}" if prefix else str(key)
        if low in _PAGING_BODY and value not in (None, False, "", [], {}):
            signs.append(f"the response has a paging field ({label})")
        elif low == "next" and value not in (None, False, "", [], {}):
            signs.append(f"the response links to a next page ({label})")
        elif (
            low in ("links", "_links")
            and "next" in json.dumps(value, default=str).lower()
        ):
            if not isinstance(value, Mapping):
                signs.append("the response links to a next page")
            else:
                next_val = next(
                    (v for k, v in value.items() if str(k).lower() == "next"),
                    None,
                )
                if next_val not in (None, False, "", [], {}):
                    signs.append(f"the response links to a next page ({label}.next)")
        elif low in _TOTAL_BODY and isinstance(records, list):
            if isinstance(value, bool) or not isinstance(value, int):
                continue
            if value != len(records):
                signs.append(
                    f"the response says {label}={value} but holds {len(records)}"
                )
        elif (
            not prefix
            and low in _NESTED_PAGING_CONTAINERS
            and isinstance(value, Mapping)
        ):
            _scan_paging_mapping(
                value,
                records=records,
                records_key=None,
                prefix=str(key),
                signs=signs,
            )


def _paging_signs(
    url: str,
    body: Any,
    records_key: Optional[str],
    headers: Optional[Mapping[str, str]] = None,
) -> tuple[list[str], list[str]]:
    """``(paged, doubts)``: why one REST response is, or may be, one page.

    ``paged`` are statements the request or response makes (a paging
    parameter, body field, nested paging/meta/links object, response header,
    or a stated total that differs); a person's declaration does not override
    them. ``doubts`` are guesses (a common page size).
    """

    signs: list[str] = []
    doubts: list[str] = []
    for key, _value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if key.lower() in _PAGING_QUERY:
            signs.append(f"the URL selects a page ({key})")
    records: Any = body
    if isinstance(body, dict):
        records = body.get(records_key) if records_key else None
        _scan_paging_mapping(
            body,
            records=records,
            records_key=records_key,
            prefix="",
            signs=signs,
        )
    if headers:
        norm_headers = {
            str(k).lower(): str(v) for k, v in headers.items() if v is not None
        }
        link_header = norm_headers.get("link", "")
        if link_header and _LINK_NEXT_RE.search(link_header):
            signs.append("the response Link header points to a next page")
        total_header = norm_headers.get("x-total-count", "").strip()
        if total_header.isdigit() and isinstance(records, list):
            total_val = int(total_header)
            if total_val != len(records):
                signs.append(
                    f"the response header X-Total-Count={total_val} but holds {len(records)}"
                )
        content_range = norm_headers.get("content-range", "").strip()
        if content_range:
            match = _CONTENT_RANGE_TOTAL_RE.search(content_range)
            if match:
                total_token = match.group(1)
                if total_token == "*":
                    signs.append(
                        "the response Content-Range header has unknown total (*)"
                    )
                elif isinstance(records, list) and int(total_token) != len(records):
                    signs.append(
                        f"the response header Content-Range total={total_token} but holds {len(records)}"
                    )
    if isinstance(records, list) and len(records) in _PAGE_SIZES:
        doubts.append(
            f"the response holds {len(records)} records, a common page size, so "
            "it may be one page"
        )
    return signs, doubts


def observed_completeness(
    url: str,
    body: Any,
    records_key: Optional[str],
    records: list[dict[str, Any]],
    *,
    target: Mapping[str, Any],
    seen_before: Optional[list[dict[str, Any]]],
    truncated: bool = False,
    headers: Optional[Mapping[str, str]] = None,
) -> tuple[Optional[str], list[str], bool]:
    """``(basis, problems, paged)``: whether one REST response held the whole
    collection, as far as the recording observed it.

    It did when the response is not paged (no paging parameter in the URL, no
    paging field, no stated total that differs from what it holds, not a
    common page size), its body was not cut, it holds the saved record, and it
    still holds every record the read returned before the save. Any doubt is a
    problem and the read stays incomplete (fail closed): a person declares it
    with ``--complete-read`` or configures paging.
    """

    problems: list[str] = []
    if truncated:
        problems.append("the response body was cut, so it may not hold every record")
    paged, doubts = _paging_signs(url, body, records_key, headers=headers)
    problems.extend(paged + doubts)
    keys = {stable_id(dict(r)) for r in records}
    if stable_id(dict(target)) not in keys:
        problems.append("the response does not hold the saved record")
    if seen_before is not None:
        lost = [r for r in seen_before if stable_id(dict(r)) not in keys]
        if lost:
            problems.append(
                f"{len(lost)} record(s) the read returned before the save are "
                "missing after it"
            )
    if problems:
        return None, problems, bool(paged)
    basis = (
        f"one unpaged response held all {len(records)} record(s)"
        + (
            ", including every record read before the save"
            if seen_before is not None
            else " (no read before the save was recorded)"
        )
        + " and the saved record"
    )
    return basis, [], False


def _surface_from_listing(
    line: Mapping[str, Any],
    listing: _Listing,
    lookup: Mapping[str, str],
    *,
    before_line: Optional[Mapping[str, Any]],
    taken: set[str],
    excluded_values: Iterable[str] = (),
) -> tuple[Optional[Surface], Optional[str]]:
    """A surface for one listing that holds the saved record, or why not."""

    url = str(line.get("url") or "")
    tpl = _templated(url, lookup)
    if _SESSION_VALUE.search(url):
        return None, f"GET {tpl.safe}: the URL carries a session token"

    excluded = set(lookup) | set(excluded_values)
    best: Optional[tuple[dict[str, Any], dict[str, str], dict[str, str]]] = None
    for resource in listing.resources:
        exact, reference = _bind_fields(
            _flat(resource, excluded_values=excluded), lookup
        )
        if not exact:
            continue
        if best is None or len(exact) > len(best[1]):
            best = (resource, exact, reference)
    if best is None:
        return None, None
    resource, exact, reference = best
    origin = _origin(url)
    source = f"GET {tpl.safe} (t={line.get('t')})"

    if listing.kind == "fhir":
        resource_type = listing.resource_type or str(resource.get("resourceType") or "")
        marker = "/" + resource_type
        if not resource_type or marker not in tpl.path:
            return None, f"GET {tpl.safe}: FHIR resource type not in the URL"
        base = origin + tpl.path[: tpl.path.rindex(marker)]
        if tpl.path_params:
            return None, (
                f"GET {tpl.safe}: the FHIR base path holds a recorded value; "
                "the FHIR check takes a fixed base and search parameters"
            )
        field_paths = {"id": "id"}
        names: set[str] = {"id"}
        bound: dict[str, str] = {}
        for dotted, param in sorted(exact.items()):
            if dotted == "id":
                continue
            name = _field_name(dotted, names)
            field_paths[name] = dotted
            bound[name] = param
        config: dict[str, Any] = {
            "kind": "fhir",
            "base_url": base,
            "resource_type": resource_type,
            "field_paths": field_paths,
        }
        if tpl.literal_query:
            config["search_params"] = dict(tpl.literal_query)
        if tpl.bound_query:
            config["search_param_exprs"] = {
                key: {"param": name} for key, name in tpl.bound_query.items()
            }
        from openadapt_flow.runtime.effects.fhir import extract_path

        def shape(res: dict[str, Any]) -> dict[str, Any]:
            return {key: extract_path(res, p) for key, p in field_paths.items()}

        after = [shape(res) for res in listing.resources]
        target = shape(resource)
        before_records, recorded = _before_records(
            before_line, listing_kind="fhir", records_key=None, shape=shape
        )
        surface = Surface(
            name=_unique_name(f"fhir_{resource_type}", taken),
            config=config,
            after=after,
            before=before_records if recorded else _minus(after, target),
            before_recorded=recorded,
            source=source,
            target=target,
            bound=bound,
            scope=sorted(set(tpl.bound_query.values())),
        )
        unscoped = sorted(
            set(reference.values())
            - set(tpl.bound_query.values())
            - set(bound.values())
        )
        if unscoped:
            surface.config["_unscoped_references"] = unscoped
        if tpl.pinned:
            surface.config["_pinned"] = tpl.pinned
        return surface, None

    bound = {path_: param for path_, param in exact.items() if "." not in path_}
    if not bound:
        return None, (
            f"GET {tpl.safe}: the recorded values sit in nested fields; "
            "the REST check reads top-level fields only"
        )
    records_path = tpl.path
    placeholders = set(tpl.path_params)
    if tpl.literal_query or tpl.bound_query:
        query = [
            f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in tpl.literal_query
        ]
        query += [
            f"{quote(k, safe='')}={{{name}}}" for k, name in tpl.bound_query.items()
        ]
        if tpl.bound_query and not tpl.path_params:
            # The query makes the path a template: double literal braces.
            records_path = records_path.replace("{", "{{").replace("}", "}}")
        records_path += "?" + "&".join(query)
        placeholders.update(tpl.bound_query.values())
    config = {
        "kind": "rest",
        "base_url": origin,
        "records_path": records_path,
        "records_key": listing.records_key,
    }
    if placeholders:
        config["path_params"] = {key: {"param": key} for key in sorted(placeholders)}
    if tpl.pinned:
        config["_pinned"] = tpl.pinned
    after = [dict(r) for r in listing.resources]
    target = dict(resource)
    before_records, recorded = _before_records(
        before_line, listing_kind="rest", records_key=listing.records_key, shape=dict
    )
    observed, incomplete, paged = observed_completeness(
        url,
        _json_body(line),
        listing.records_key,
        after,
        target=target,
        seen_before=before_records if recorded else None,
        truncated=bool(line.get("response_truncated")),
        headers=line.get("response_headers")
        if isinstance(line.get("response_headers"), Mapping)
        else None,
    )
    surface = Surface(
        name=_unique_name(tpl.safe.replace("*", "x").strip("/") or "records", taken),
        config=config,
        after=after,
        before=before_records if recorded else _minus(after, target),
        before_recorded=recorded,
        source=source,
        target=target,
        bound=bound,
        scope=sorted(placeholders),
        observed_complete=observed,
        incomplete=incomplete,
        paged=paged,
    )
    return surface, None


def _before_records(
    line: Optional[Mapping[str, Any]],
    *,
    listing_kind: str,
    records_key: Optional[str],
    shape: Any,
) -> tuple[list[dict[str, Any]], bool]:
    if line is None:
        return [], False
    body = _json_body(line)
    records: Any = None
    if listing_kind == "fhir":
        if isinstance(body, dict) and body.get("resourceType") == "Bundle":
            records = [
                entry["resource"]
                for entry in body.get("entry") or []
                if isinstance(entry, dict) and isinstance(entry.get("resource"), dict)
            ]
    elif records_key is None:
        records = body if isinstance(body, list) else None
    elif isinstance(body, dict):
        records = body.get(records_key)
    if not isinstance(records, list):
        return [], False
    return [shape(r) for r in records if isinstance(r, dict)], True


def _minus(
    records: list[dict[str, Any]], target: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """``records`` without one copy of ``target``."""

    key = stable_id(dict(target))
    out: list[dict[str, Any]] = []
    removed = False
    for record in records:
        if not removed and stable_id(dict(record)) == key:
            removed = True
            continue
        out.append(dict(record))
    return out


def reads_from_network(
    recording_dir: Path, params: Mapping[str, str], search: ReadSearch
) -> None:
    """Add the GET that returns the saved record to ``search``."""

    network = load_network(recording_dir)
    if not network:
        return
    from openadapt_flow.network_capture import bodies_mode

    search.raw_capture = bodies_mode(recording_dir) == "raw"
    lookup, _ = param_lookup(params)
    first, last, writes = save_window(recording_dir, network)
    search.save_t = last
    search.write_requests = writes
    if not writes:
        search.notes.append(
            "the capture holds no accepted write request; reads are taken after "
            "the Save step's time"
        )
    gets = [
        line
        for line in network
        if str(line.get("method") or "").upper() == "GET" and _ok(line)
    ]
    after_gets = [line for line in gets if last is None or _t(line) > last]
    hidden = [
        line
        for line in after_gets
        if response_hidden(line, raw_capture=search.raw_capture)
    ]
    if hidden:
        # A record check compares whole records; a minimized response holds
        # only declared fields (or, for a page, nothing), so it is not read.
        search.notes.append(
            f"{len(hidden)} read(s) after the save have responses the capture "
            "kept only declared fields of; a record check from the capture "
            "reads whole records, so record with --capture-network-bodies raw"
        )
    candidates: list[tuple[tuple[Any, ...], Surface]] = []
    rejected: list[str] = []
    seen_urls: set[str] = set()
    names: set[str] = set(search.taken)
    for line in after_gets:
        url = str(line.get("url") or "")
        if url in seen_urls:
            continue
        seen_urls.add(url)
        before_line = None
        if first is not None:
            for earlier in gets:
                if earlier.get("url") == url and _t(earlier) < first:
                    before_line = earlier
        for listing in _listings(_json_body(line)):
            surface, why = _surface_from_listing(
                line,
                listing,
                lookup,
                before_line=before_line,
                taken=names,
                excluded_values=params.values(),
            )
            if why:
                rejected.append(why)
            if surface is None:
                continue
            rank = (
                len(surface.bound),
                "id" in (surface.target or {}),
                surface.before_recorded,
                -_t(line),
            )
            candidates.append((rank, surface))
    if not candidates:
        if after_gets:
            search.notes.append(
                f"{len(after_gets)} read(s) after the save, none returning a "
                "record with the recorded values"
            )
        search.notes.extend(rejected)
        return
    candidates.sort(key=lambda item: item[0], reverse=True)
    chosen = candidates[0][1]
    search.taken.update({chosen.name, chosen.content_name})
    search.surfaces.append(chosen)
    for _rank, other in candidates[1:]:
        search.notes.append(
            f"also returns the saved record: {other.source} (not used; the check "
            f"reads {chosen.source})"
        )
    read_back = {str((chosen.target or {}).get(fld)) for fld in chosen.bound}
    for line in writes:
        sent = set(_write_values(line, excluded_values=params.values()).values())
        if not sent & read_back:
            # A withheld value may be the one read back, or not: say which
            # the capture can't show instead of "no read returns it".
            tpl = _templated(str(line.get("url") or ""), lookup)
            why = (
                _write_unseen(line, raw_capture=search.raw_capture)
                or "no read returns what this request sent"
            )
            search.uncovered.append(f"{line.get('method')} {tpl.safe}: {why}")


# -- database read path --------------------------------------------------------


def reads_from_sqlite(
    db_path: Path, params: Mapping[str, str], search: ReadSearch
) -> None:
    """Every table: the ones holding the saved row are read, the rest guarded.

    A table that can't be read (an irregular name or column, too many rows)
    is listed in ``uncovered`` and the read is not complete.
    """

    lookup, _ = param_lookup(params)
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise SynthesisError(f"cannot open {db_path} read-only: {exc}") from exc
    complete = True
    try:
        conn.row_factory = sqlite3.Row
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for table in tables:
            if not _PLAIN_NAME.match(table):
                search.uncovered.append(
                    "a table with an irregular name: the check can't read it"
                )
                complete = False
                continue
            count = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            if count > MAX_SCAN_ROWS:
                search.uncovered.append(
                    f"table {table}: {count} rows, too many to scan for the saved row"
                )
                complete = False
                continue
            columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
            if not all(_PLAIN_NAME.match(str(c)) for c in columns):
                search.uncovered.append(
                    f"table {table}: a column with an irregular name; the check "
                    "can't read it"
                )
                complete = False
                continue
            # Cells as the check's own SQL read returns them (binary as hex),
            # so the scan and the generated read compare equal.
            rows = [
                {k: read_cell(r[k]) for k in r.keys()}
                for r in conn.execute(f'SELECT * FROM "{table}"')
            ]
            best: Optional[tuple[dict[str, Any], dict[str, str]]] = None
            for row in rows:
                exact, _ = _bind_fields(
                    {k: v for k, v in row.items() if k != "id"}, lookup
                )
                if exact and (best is None or len(exact) > len(best[1])):
                    best = (row, exact)
            query = f'SELECT * FROM "{table}"'
            config: dict[str, Any] = {
                "kind": "sql",
                "sqlite_database": str(db_path),
                "sql_query": query,
            }
            name = _unique_name(table, search.taken)
            if best is None:
                search.surfaces.append(
                    Surface(
                        name=name,
                        config=config,
                        after=rows,
                        before=list(rows),
                        before_recorded=False,
                        source=f"table {table}",
                    )
                )
                continue
            row, bound = best
            scope = {
                column: param
                for column, param in bound.items()
                if _identity_like(params.get(param, ""))
            }
            if scope:
                slots = {
                    param: f"p{i}"
                    for i, param in enumerate(sorted(set(scope.values())))
                }
                where = " AND ".join(
                    f'"{column}" = :{slots[param]}'
                    for column, param in sorted(scope.items())
                )
                config["sql_query"] = f"{query} WHERE {where}"
                config["sql_query_params"] = {
                    slot: {"param": param} for param, slot in sorted(slots.items())
                }
                visible = [
                    r
                    for r in rows
                    if all(str(r.get(c)) == params[p] for c, p in scope.items())
                ]
            else:
                visible = rows
            search.surfaces.append(
                Surface(
                    name=name,
                    config=config,
                    after=visible,
                    before=_minus(visible, row),
                    before_recorded=False,
                    source=f"table {table}",
                    target=row,
                    bound=bound,
                    scope=sorted(set(scope.values())),
                )
            )
            if scope:
                # The scoped read can't see another subject's rows in the same
                # table, so an edit there would pass. Read the table whole too:
                # the frame then sees every row the save didn't declare.
                search.surfaces.append(
                    Surface(
                        name=_unique_name(f"{table}_all", search.taken),
                        config={
                            "kind": "sql",
                            "sqlite_database": str(db_path),
                            "sql_query": query,
                        },
                        after=rows,
                        before=_minus(rows, row),
                        before_recorded=False,
                        source=f"table {table}, every row",
                        target=row,
                        bound=bound,
                    )
                )
    finally:
        conn.close()
    if complete:
        search.closed_world = True
        search.closed_world_basis = "database"


# -- an existing verifier section ----------------------------------------------


def reads_from_verifier(
    section: Mapping[str, Any],
    params: Mapping[str, str],
    search: ReadSearch,
    *,
    snapshots: Optional[Mapping[str, Any]] = None,
) -> None:
    """Read once through a reviewed verifier section and find the saved record.

    ``snapshots`` is ``sor_snapshots.json`` from ``record --verify`` when the
    recording has one; its ``before`` read becomes the baseline.
    """

    from openadapt_flow.deployment import EffectsConfig, build_effect_verifier

    cfg = EffectsConfig.model_validate(dict(section))
    verifier = build_effect_verifier(cfg, params)
    if verifier is None:
        raise SynthesisError("the verifier section builds no verifier")
    state = verifier.capture_pre_state()
    if not state.reachable:
        raise SynthesisError("the verifier could not read the system of record")
    lookup, _ = param_lookup(params)
    best: Optional[tuple[dict[str, Any], dict[str, str]]] = None
    for record in state.records:
        exact, _ = _bind_fields(
            {
                k: v
                for k, v in record.items()
                if k != "id" and not isinstance(v, (dict, list))
            },
            lookup,
        )
        if exact and (best is None or len(exact) > len(best[1])):
            best = (record, exact)
    if best is None:
        search.notes.append(
            f"the {cfg.kind} read returns {len(state.records)} record(s), none "
            "holding the recorded values"
        )
        return
    before: list[dict[str, Any]] = []
    recorded = False
    if snapshots and isinstance(snapshots.get("before"), dict):
        prior = snapshots["before"].get("records")
        if isinstance(prior, list):
            before = [r for r in prior if isinstance(r, dict)]
            recorded = True
    record, bound = best
    search.surfaces.append(
        Surface(
            name=_unique_name(f"{cfg.kind or 'records'}_read", search.taken),
            config=dict(section),
            after=list(state.records),
            before=before if recorded else _minus(list(state.records), record),
            before_recorded=recorded,
            source=f"the {cfg.kind} verifier section",
            target=record,
            bound=bound,
        )
    )


def _apply_sent_constants(search: ReadSearch, params: Mapping[str, str]) -> None:
    """Match also on fields the save sent with a fixed (non-parameter) value,
    under the same field name: they tell the saved record apart from other
    records of the same subject."""

    lookup, _ = param_lookup(params)
    sent = [
        _write_values(line, excluded_values=params.values())
        for line in search.write_requests
    ]
    for line in search.write_requests:
        why = _write_unseen(line, raw_capture=search.raw_capture)
        if why:
            # Fewer sent constants to tell the saved record apart: say so.
            search.notes.append(f"the check can't match on every sent value: {why}")
    for surface in search.surfaces:
        if not surface.is_target:
            continue
        for fld, value in (surface.target or {}).items():
            if fld in surface.bound or fld == "id" or value is None:
                continue
            if str(value) in lookup or not str(value).strip():
                continue
            if any(str(values.get(fld)) == str(value) for values in sent):
                surface.constants[fld] = str(value)


def _apply_completeness(search: ReadSearch, *, complete_read: bool) -> None:
    """Set ``records_complete: true`` on each REST read whose completeness is
    established, and say why on the others.

    Established means a person declared it (``--complete-read``) and nothing
    the request or response said contradicts it, or one response was observed
    to hold the whole collection (:func:`observed_completeness`). Otherwise the
    read is left without it, so ``verify-run`` returns INDETERMINATE (fail
    closed) and the check stays a draft.
    """

    for surface in search.surfaces:
        cfg = surface.config
        if str(cfg.get("kind") or "").strip().lower() != "rest":
            continue
        if cfg.get("records_complete") is True:
            surface.complete_basis = surface.complete_basis or "configured"
            continue
        if cfg.get("records_next_path") or cfg.get("records_total_path"):
            continue
        if complete_read and not surface.paged:
            surface.complete_basis = "declared"
        elif surface.observed_complete:
            surface.complete_basis = "observed"
        if surface.complete_basis is not None:
            cfg["records_complete"] = True
            continue
        why = "; ".join(surface.incomplete) or "no response of this read was checked"
        if complete_read:
            search.notes.append(
                f"{surface.name}: declared complete, but the read says it is paged "
                f"({why}); records_complete is not set"
            )
        else:
            search.notes.append(
                f"{surface.name}: completeness not observed ({why}); declare it "
                "with --complete-read or configure the read's paging"
            )


# ---------------------------------------------------------------------------
# Effects
# ---------------------------------------------------------------------------


def _effect(
    surface_name: str,
    note: str,
    *,
    match: Mapping[str, ValueExpr],
    expected_count: int,
    forbid_collateral_loss: bool,
    confirmed: bool,
) -> Effect:
    return Effect(
        kind=EffectKind.RECORD_WRITTEN,
        match=dict(match),
        expected_count=expected_count,
        count_new_only=True,
        forbid_collateral_loss=forbid_collateral_loss,
        risk="irreversible",
        probe=surface_probe(surface_name, note),
        needs_operator_confirmation=not confirmed,
    )


def effects_for(
    surfaces: Iterable[Surface], *, confirmed: bool = False
) -> list[Effect]:
    """The effect contract for a set of surfaces (each surface in turn)."""

    effects: list[Effect] = []
    for surface in surfaces:
        if surface.is_target:
            match = {
                fld: ValueExpr(param=p) for fld, p in sorted(surface.bound.items())
            }
            match.update(
                {
                    fld: ValueExpr(literal=v)
                    for fld, v in sorted(surface.constants.items())
                }
            )
            effects.append(
                _effect(
                    surface.name,
                    "exactly one new record with the run's values; no record "
                    "that was there before may disappear",
                    match=match,
                    expected_count=1,
                    forbid_collateral_loss=True,
                    confirmed=confirmed,
                )
            )
            if surface.store_wide:
                effects.append(
                    _effect(
                        surface.name,
                        "the save adds exactly one row to the whole store read",
                        match={},
                        expected_count=1,
                        forbid_collateral_loss=False,
                        confirmed=confirmed,
                    )
                )
        else:
            effects.append(
                _effect(
                    surface.name,
                    "the save adds no row here",
                    match={},
                    expected_count=0,
                    forbid_collateral_loss=False,
                    confirmed=confirmed,
                )
            )
            if not surface.has_ids:
                effects.append(
                    _effect(
                        surface.name,
                        "no row here changes or disappears",
                        match=_NO_RECORD,
                        expected_count=0,
                        forbid_collateral_loss=True,
                        confirmed=confirmed,
                    )
                )
        if surface.has_ids:
            effects.append(
                _effect(
                    surface.content_name,
                    "no record that was there before changes or disappears "
                    "(records compared by content, not id)",
                    match=_NO_RECORD,
                    expected_count=0,
                    forbid_collateral_loss=True,
                    confirmed=confirmed,
                )
            )
    return effects


def _clean(config: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in config.items() if not k.startswith("_")}


def verifier_section(surfaces: list[Surface]) -> dict[str, Any]:
    """The ``verifier:`` section: one read per surface, plus content twins."""

    out: dict[str, Any] = {}
    for surface in surfaces:
        names = [surface.name] + ([surface.content_name] if surface.has_ids else [])
        for name in names:
            if name in out:
                raise SynthesisError(f"two reads share the name {name!r}")
        out[surface.name] = _clean(surface.config)
        if surface.has_ids:
            twin = _clean(surface.config)
            twin["records_drop_fields"] = ["id"]
            out[surface.content_name] = twin
    return {"kind": "surfaces", "surfaces": out}


def _without_ids(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in r.items() if k != "id"} for r in records]


def _signature(records: list[dict[str, Any]]) -> Counter:
    return Counter(json.dumps(r, sort_keys=True, default=str) for r in records)


def check_reads(
    surfaces: list[Surface],
    section: Mapping[str, Any],
    params: Mapping[str, str],
    *,
    read_contexts: Mapping[str, RestReadContext] | None = None,
) -> list[str]:
    """Build every generated read; run each database read and compare it with
    what the scan saw. Returns the problems (no record values)."""

    from openadapt_flow.deployment import EffectsConfig, build_effect_verifier

    problems: list[str] = []
    configs = section.get("surfaces", {})
    for surface in surfaces:
        if surface.config.get("_pinned"):
            problems.append(
                f"{surface.name}: the read's path names one fixed record; bind it "
                "to a run input or confirm it is not the demonstration's record"
            )
        for name in (surface.name, surface.content_name):
            if name not in configs:
                continue
            try:
                cfg = EffectsConfig.model_validate(configs[name])
                verifier = build_effect_verifier(
                    cfg, params, read_context=(read_contexts or {}).get(name)
                )
            except Exception as exc:  # noqa: BLE001 - any build failure is a problem
                problems.append(f"{name}: the generated read does not build ({exc})")
                continue
            if (cfg.kind or "none").strip().lower() == "rest":
                has_paging_or_complete_contract = (
                    bool(cfg.records_next_path and cfg.records_next_path.strip())
                    or bool(cfg.records_total_path and cfg.records_total_path.strip())
                    or cfg.records_complete is True
                )
                if not has_paging_or_complete_contract:
                    problems.append(
                        f"{name}: REST read completeness is not declared; configure "
                        "records_next_path, records_total_path, or validated "
                        "records_complete semantics"
                    )
                if (
                    cfg.records_next_path
                    and not cfg.records_snapshot_path
                    and cfg.records_consistency is None
                ):
                    problems.append(
                        f"{name}: a paged REST read needs reviewed immutable "
                        "snapshot semantics in records_snapshot_path"
                    )
                if cfg.records_read_context is None:
                    continue
            if (
                configs[name].get("kind") not in ("sql", "rest", "fhir")
                or verifier is None
            ):
                continue
            if cfg.kind == "fhir" and cfg.records_read_context is None:
                continue
            state = verifier.capture_pre_state()
            expected = surface.after
            if name == surface.content_name:
                expected = _without_ids(surface.after)
            if not state.reachable:
                problems.append(f"{name}: the generated query does not run")
            elif _signature(state.records) != _signature(expected):
                problems.append(
                    f"{name}: the generated query returns {len(state.records)} "
                    f"row(s), the scan saw {len(expected)}"
                )
    return problems


# ---------------------------------------------------------------------------
# Proof against injected bad writes (recorded-state)
# ---------------------------------------------------------------------------


@dataclass
class FaultResult:
    fault: str
    detail: str
    #: True when the save was correct (only the clean case).
    correct: bool
    #: True when the check passed every effect.
    passed: bool
    reasons: list[str] = field(default_factory=list)
    #: True when the fault could not be built (the check is not credited).
    untestable: bool = False

    @property
    def ok(self) -> bool:
        if self.untestable:
            return False
        return self.passed if self.correct else not self.passed

    def as_dict(self) -> dict[str, Any]:
        return {
            "fault": self.fault,
            "detail": self.detail,
            "correct_save": self.correct,
            "check_passed": self.passed,
            "result": (
                "untestable"
                if self.untestable
                else "clean pass"
                if self.correct and self.passed
                else "false stop"
                if self.correct
                else "caught"
                if not self.passed
                else "MISSED"
            ),
            "reasons": self.reasons,
        }


def _fresh_id(records: list[dict[str, Any]]) -> Any:
    ids = [int(r["id"]) for r in records if isinstance(r.get("id"), int)]
    if ids:
        return max(ids) + 1000
    return "fault-" + str(len(records) + 1000)


_State = tuple[list[dict[str, Any]], list[dict[str, Any]]]


def _judge(
    effects: list[Effect],
    surfaces: list[Surface],
    states: Mapping[str, _State],
    params: Mapping[str, str],
) -> tuple[bool, list[str]]:
    from openadapt_flow.runtime.effects.surfaces import surface_of

    views: dict[str, _State] = {}
    for surface in surfaces:
        before, after = states[surface.name]
        views[surface.name] = (before, after)
        if surface.has_ids:
            views[surface.content_name] = (_without_ids(before), _without_ids(after))
    reasons: list[str] = []
    for effect in effects:
        name = surface_of(effect) or ""
        if name not in views:
            reasons.append(f"effect routes to unknown surface {name!r}")
            continue
        before, after = views[name]
        verdict = judge_records(
            effect.resolve(params),
            EffectState(substrate="proof", reachable=True, records=before),
            after,
            substrate="proof",
        )
        if verdict.verdict is not Verdict.CONFIRMED:
            reasons.append(f"{name}: {verdict.reason}")
    return not reasons, reasons


def _changed(record: dict[str, Any]) -> dict[str, Any]:
    """``record`` with one non-id field changed (or one added)."""

    out = dict(record)
    for key, value in out.items():
        if key != "id" and isinstance(value, str):
            out[key] = value + " (changed)"
            return out
    out["_changed"] = "1"
    return out


def prove_against_faults(
    surfaces: list[Surface],
    effects: list[Effect],
    params: Mapping[str, str],
    *,
    closed_world: bool,
) -> list[FaultResult]:
    """Judge the check on the clean save and on each injected bad write.

    The bad writes are the persistence faults of ``benchmark/effect_e2e``,
    built from the records the recording saw, plus another record changed or
    deleted. Transport faults (a rejected write, an expired session, a
    timeout) are handled by the actuator before any check runs, so they are
    not repeated here.
    """

    base: dict[str, _State] = {
        s.name: (list(s.before), list(s.after)) for s in surfaces
    }
    results: list[FaultResult] = []

    def run(
        fault: str, detail: str, states: Mapping[str, _State], *, correct: bool = False
    ) -> None:
        passed, reasons = _judge(effects, surfaces, states, params)
        results.append(FaultResult(fault, detail, correct, passed, reasons))

    def miss(fault: str, detail: str, reason: str) -> None:
        results.append(FaultResult(fault, detail, False, True, [reason]))

    def other_records(
        surface: Surface,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], bool]:
        """A record that was there before (injected when there was none)."""

        before, after = base[surface.name]
        target_key = stable_id(surface.target) if surface.target else None
        for record in before:
            if stable_id(record) != target_key and record in after:
                return before, record, False
        seed = dict(surface.target or (after[-1] if after else {}))
        for fld in list(surface.bound) + list(surface.constants):
            seed[fld] = f"other {seed.get(fld)}"
        if "id" in seed or surface.has_ids:
            seed["id"] = _fresh_id(before + after)
        else:
            seed["_other"] = "1"
        return before + [seed], seed, True

    run("ok", "the clean save as recorded", base, correct=True)

    for surface in surfaces:
        before, after = base[surface.name]
        if surface.is_target:
            target = surface.target or {}
            without = _minus(after, target)
            run(
                "no_persist",
                f"nothing saved in {surface.name}",
                {**base, surface.name: (before, without)},
            )
            for fld in sorted(surface.bound):
                run(
                    "partial",
                    f"{surface.name}.{fld} dropped",
                    {
                        **base,
                        surface.name: (before, without + [dict(target, **{fld: ""})]),
                    },
                )
            copy = dict(target)
            if "id" in copy:
                copy["id"] = _fresh_id(after)
            run(
                "duplicate",
                f"saved twice in {surface.name}",
                {**base, surface.name: (before, after + [copy])},
            )
            if surface.store_wide:
                # The read is the whole store: a stray row written to another
                # collection lands here, with values unlike the saved record's.
                elsewhere = dict(target)
                for fld in list(surface.bound) + list(surface.constants):
                    elsewhere[fld] = f"stray {elsewhere.get(fld)}"
                if "id" in elsewhere or surface.has_ids:
                    elsewhere["id"] = _fresh_id(after + before)
                # Only a bare-list root is the whole store in one list; on an
                # object root this is an unrelated row in the saved record's
                # own collection (other collections have their own reads).
                whole = surface.config.get("records_key") is None
                run(
                    "collateral_unaudited" if whole else "unrelated_row",
                    (
                        f"a stray row written elsewhere in the store (it shows in "
                        f"{surface.name})"
                        if whole
                        else f"an unrelated row added to {surface.name}"
                    ),
                    {**base, surface.name: (before, after + [elsewhere])},
                )

            identity = [
                f for f, p in surface.bound.items() if _identity_like(params.get(p, ""))
            ]
            if not identity and not surface.scope:
                miss(
                    "wrong_record",
                    f"{surface.name}: saved on another record",
                    "no recorded value identifies the record, and the read is "
                    "not scoped by one",
                )
            for fld in sorted(identity):
                moved = dict(target, **{fld: f"{target.get(fld)}-other"})
                run(
                    "wrong_record",
                    f"{surface.name}: saved on another {fld}",
                    {**base, surface.name: (before, without + [moved])},
                )
            for param in sorted(
                set(surface.scope) - {surface.bound[f] for f in identity}
            ):
                run(
                    "wrong_record",
                    f"{surface.name}: saved under another {param}, which the read "
                    "is scoped by",
                    {**base, surface.name: (before, without)},
                )

            telling = [f for f in surface.bound if f not in identity]
            telling += sorted(surface.constants)
            if not telling:
                miss(
                    "stale",
                    f"{surface.name}: the save destroyed another record of the same "
                    "subject",
                    "every checked field identifies the subject, so another record "
                    "of the same subject looks like the saved one",
                )
            else:
                concurrent = dict(target)
                if "id" in concurrent:
                    concurrent["id"] = _fresh_id(after + before)
                for fld in telling:
                    concurrent[fld] = f"concurrent {concurrent.get(fld)}"
                run(
                    "stale",
                    f"{surface.name}: the save destroyed another record of the same "
                    "subject",
                    {**base, surface.name: (before + [concurrent], after)},
                )
        else:
            stray: dict[str, Any] = dict(after[-1]) if after else {}
            if "id" in stray or surface.has_ids:
                stray["id"] = _fresh_id(after + before)
            else:
                stray["_stray"] = "1"
            run(
                "collateral_unaudited",
                (
                    f"a stray row written to a collection {surface.name} did not "
                    "show when probed (a new list in the store read)"
                    if surface.config.get("records_other_lists")
                    else f"a stray row written to {surface.name}"
                ),
                {**base, surface.name: (before, after + [stray])},
            )

        prior, other, injected = other_records(surface)
        current = after + [dict(other)] if injected else list(after)
        at = current.index(other)
        changed = current[:at] + [_changed(other)] + current[at + 1 :]
        run(
            "changed",
            f"{surface.name}: another record changed by the save",
            {**base, surface.name: (prior, changed)},
        )
        run(
            "deleted",
            f"{surface.name}: another record deleted by the save",
            {**base, surface.name: (prior, current[:at] + current[at + 1 :])},
        )

    if not closed_world:
        miss(
            "collateral_unaudited",
            "a stray row written to a table this check does not read",
            "the check reads only "
            + ", ".join(s.name for s in surfaces)
            + "; a write anywhere else passes it (give a database read path with "
            "--db, or more reads)",
        )
    return results


# ---------------------------------------------------------------------------
# One call
# ---------------------------------------------------------------------------


@dataclass
class Proposal:
    """The proposed check and everything the reviewer needs to judge it."""

    params: dict[str, str]
    search: ReadSearch
    effects: list[Effect]
    verifier: dict[str, Any]
    faults: list[FaultResult]
    live: Optional[dict[str, Any]] = None
    identity: Optional[dict[str, Any]] = None
    #: The fault gate's coverage record (``openadapt_flow/fault_gate.py``):
    #: on a copy of the database with ``fault_gate``, else mapped from the
    #: recorded-state faults above.
    coverage: Optional[Any] = None
    refusal_reason: Optional[str] = None

    @property
    def misses(self) -> list[str]:
        out = [
            f"{r.fault}: {r.detail}"
            + (f" ({'; '.join(r.reasons)})" if r.reasons else "")
            for r in self.faults
            if not r.ok
        ]
        out += [f"not covered: {item}" for item in self.search.uncovered]
        out += [f"read: {item}" for item in self.search.problems]
        if self.live is not None:
            out += [f"live {m}" for m in self.live.get("misses", [])]
        if self.coverage is not None and self.coverage.test_copy != "recorded_states":
            if not self.coverage.clean_pass:
                out.append("fault gate: the clean save did not verify on the copy")
            out += [
                f"fault gate {case['fault']}: {case['detail']} ({case['result']})"
                for case in self.coverage.cases
                if case["applicable"] and case["result"] != "killed"
            ]
        return out

    @property
    def refused(self) -> bool:
        """A probed or observed read can't see the whole save: no check."""
        found = self.search.read_discovery or {}
        return found.get("status") == "refused" or self.refusal_reason is not None

    @property
    def working(self) -> bool:
        if self.refused:
            return False
        if not self.effects or not any(s.is_target for s in self.search.surfaces):
            return False
        if self.live is not None and not self.live.get("passed"):
            return False
        return not self.misses

    def proof(self) -> dict[str, Any]:
        targets = [s for s in self.search.surfaces if s.is_target]
        reads = []
        for s in self.search.surfaces:
            completeness = (
                {
                    "records_complete": s.complete_basis,
                    "completeness": (
                        s.observed_complete
                        if s.observed_complete
                        else "; ".join(s.incomplete) or None
                    ),
                }
                if str(s.config.get("kind") or "").lower() == "rest"
                else {}
            )
            reads.append(
                {
                    "surface": s.name,
                    "source": s.source,
                    "role": "saved record" if s.is_target else "no row added",
                    "checked_fields": sorted(s.bound) + sorted(s.constants),
                    "baseline": "recorded" if s.before_recorded else "derived",
                    **completeness,
                }
            )
            if s.has_ids:
                reads.append(
                    {
                        "surface": s.content_name,
                        "source": s.source + ", compared by content",
                        "role": "no record changed or removed",
                        "checked_fields": [],
                        "baseline": "recorded" if s.before_recorded else "derived",
                        **completeness,
                    }
                )
        return {
            "schema": PROOF_SCHEMA,
            "status": (
                "refused" if self.refused else "working" if self.working else "draft"
            ),
            "approved": False,
            "reads": reads,
            **(
                {"rest_setup_observations": self.search.rest_setup_observations}
                if self.search.rest_setup_observations
                else {}
            ),
            "not_read_back": sorted(
                set(self.params) - {p for s in targets for p in s.bound.values()}
            ),
            "uncovered_write_targets": list(self.search.uncovered),
            "read_problems": list(self.search.problems),
            "closed_world": self.search.closed_world_basis,
            "faults": [r.as_dict() for r in self.faults],
            "live": self.live,
            "misses": self.misses,
            "notes": list(self.search.notes),
            "read_discovery": self.search.read_discovery,
            "identity": self.identity,
            **(
                {
                    "refusal_reason": self.refusal_reason
                    or (self.search.read_discovery or {}).get("reason")
                }
                if (
                    self.refusal_reason is not None
                    or (self.search.read_discovery or {}).get("reason") is not None
                )
                else {}
            ),
            "coverage": (
                None
                if self.coverage is None
                else {
                    "test_copy": self.coverage.test_copy,
                    "killed": self.coverage.killed,
                    "applicable": self.coverage.applicable,
                    "sha256": self.coverage.digest(),
                }
            ),
        }


def synthesize(
    recording_dir: Optional[Path],
    *,
    params: Optional[Mapping[str, str]] = None,
    db_path: Optional[Path] = None,
    verifier: Optional[Mapping[str, Any]] = None,
    complete_read: bool = False,
    fault_gate: bool = False,
    rest_setups: Optional[list[RestReadSetup]] = None,
    rest_read_contexts: Optional[Mapping[str, RestReadContext]] = None,
    probe_reads: bool = False,
    probe_base: Optional[str] = None,
) -> Proposal:
    """Find the read, build the check, and run the recorded-state fault test.

    ``complete_read`` records a person's statement that the reads return
    everything the save can change (one store, no other tables). It is not
    proven: the proof says it was declared. It also sets
    ``records_complete: true`` on each REST read that does not say it is
    paged; a REST read observed to return its whole collection in one
    response gets it without the statement (:func:`_apply_completeness`).

    ``probe_reads``: when no recorded read returns the saved record, derive
    candidate reads from the captured write and probe them with ``GET`` on
    the local machine (``probe_base``, or the recorded origin when it is
    local); see :mod:`openadapt_flow.read_discovery`.
    """

    if params is None:
        params = recorded_params(recording_dir) if recording_dir else {}
    params = dict(params)
    if not params:
        raise SynthesisError(
            "the recording holds no parameter values (meta.json params), so "
            "there is nothing to find the saved record by"
        )
    search = ReadSearch()
    _, shared = param_lookup(params)
    search.notes.extend(shared)
    if recording_dir is not None:
        reads_from_network(Path(recording_dir), params, search)
    if verifier is not None:
        snapshots = None
        if recording_dir is not None:
            snap = Path(recording_dir) / "sor_snapshots.json"
            if _sealed.is_file(snap):
                try:
                    snapshots = json.loads(_sealed.read_text(snap))
                except ValueError:
                    snapshots = None
        reads_from_verifier(verifier, params, search, snapshots=snapshots)
    if db_path is not None:
        reads_from_sqlite(Path(db_path), params, search)
    if probe_reads and not any(s.is_target for s in search.surfaces):
        from openadapt_flow.read_discovery import cover, discover

        promoted = discover(params, search, probe_base=probe_base)
        if promoted is not None and not complete_read and not search.closed_world:
            # The probed read is the written collection only. Before the
            # refusal below, look for a read that covers the whole save.
            captured = load_network(Path(recording_dir)) if recording_dir else []
            cover(params, search, promoted, captured=captured, probe_base=probe_base)
    if not any(s.is_target for s in search.surfaces):
        return Proposal(params, search, [], {}, [])
    if rest_setups is not None:
        from openadapt_flow.rest_setup import apply_rest_setups

        apply_rest_setups(
            search, rest_setups, contexts=rest_read_contexts, params=params
        )
    _apply_sent_constants(search, params)
    if complete_read and not search.closed_world:
        search.closed_world = True
        search.closed_world_basis = "declared"
        search.notes.append(
            "a person declared that the reads return everything the save can "
            "change; writes elsewhere are not tested"
        )
    for surface in search.surfaces:
        for name in surface.config.get("_unscoped_references", []):
            search.notes.append(
                f"{surface.name}: the record names parameter {name!r} only as a "
                "reference the read is not scoped by; that link is not checked"
            )
    _apply_completeness(search, complete_read=complete_read)
    effects = effects_for(search.surfaces)
    section = verifier_section(search.surfaces)
    search.problems.extend(
        check_reads(
            search.surfaces, section, params, read_contexts=search.rest_read_contexts
        )
    )
    faults = prove_against_faults(
        search.surfaces,
        effects_for(search.surfaces, confirmed=True),
        params,
        closed_world=search.closed_world,
    )
    proposal = Proposal(params, search, effects, section, faults)
    _refuse_partial_read(proposal)
    cfg = gate_config(proposal)
    if fault_gate and db_path is not None:
        proposal.coverage = gate_on_database(proposal, Path(db_path), cfg)
    if proposal.coverage is None and cfg is not None:
        proposal.coverage = coverage_from_recorded(proposal.faults, cfg)
    return proposal


def _refuse_partial_read(proposal: Proposal) -> None:
    """Refuse a check built on a read that can't see the whole save.

    A probe or partial observed read finds the collection the save wrote, not
    the store. When the fault test shows a write outside the reads would pass
    (``collateral_unaudited``), or the capture holds a write no read covers,
    a CONFIRMED from that check could hide a wrong write elsewhere. So no
    runnable check is emitted: the read stays proposed only, with the reason,
    and a person decides (``--complete-read``, ``--db`` or a fuller read).
    """

    unaudited = [
        f"{r.fault}: {r.detail}"
        for r in proposal.faults
        if r.fault == "collateral_unaudited" and not r.ok
    ] + [f"not covered: {item}" for item in proposal.search.uncovered]
    if not unaudited:
        return
    found = proposal.search.read_discovery
    if found and found.get("status") == "promoted":
        covering = found.get("covering_read") or {}
        searched = (
            f" No read covering the whole save was found: {covering['reason']}."
            if covering.get("status") == "not found" and covering.get("reason")
            else ""
        )
        scope = (
            "covers only the written collection"
            if not covering.get("status") == "promoted"
            else "does not cover the whole save"
        )
        found.update(
            status="refused",
            needs_operator_confirmation=True,
            reason=(
                f"the probed read {found.get('read')} {scope}, and a write outside "
                "it would pass the check ("
                + "; ".join(unaudited)
                + ")."
                + searched
                + " No runnable check was written; confirm the read covers "
                "everything the save can change (--complete-read), give --db, or "
                "name a fuller read"
            ),
        )
        proposal.refusal_reason = found["reason"]
        proposal.search.notes.append(f"read discovery: {found['reason']}")
    elif proposal.search.surfaces:
        read_names = ", ".join(s.name for s in proposal.search.surfaces)
        proposal.refusal_reason = (
            f"the recorded read {read_names} covers only the recorded "
            "records, and a write outside it would pass the check ("
            + "; ".join(unaudited)
            + "). No runnable check was written; confirm the read covers "
            "everything the save can change (--complete-read), give --db, or "
            "name a fuller read"
        )
        proposal.search.notes.append(
            f"recorded read refusal: {proposal.refusal_reason}"
        )


_refuse_partial_probed_read = _refuse_partial_read


# ---------------------------------------------------------------------------
# The fault gate (docs/VERIFICATION_COVERAGE.md section 2)
# ---------------------------------------------------------------------------

#: Recorded-state fault -> fault-gate class.
_RECORDED_CLASS = {
    "no_persist": "missing",
    "partial": "partial",
    "duplicate": "duplicate",
    "wrong_record": "wrong_record",
    "stale": "unrelated_edit",
    "changed": "unrelated_edit",
    "deleted": "unrelated_edit",
    "collateral_unaudited": "unrelated_edit",
    "unrelated_row": "unrelated_edit",
}


def gate_config(proposal: Proposal) -> Optional[Any]:
    """The proposed check as ``verify-run`` would read it once confirmed."""

    from openadapt_flow.verify_run import VerifyRunError, parse_verify_config

    if not proposal.effects or not proposal.verifier:
        return None
    try:
        return parse_verify_config(
            {
                "schema_version": "openadapt.verify/v1",
                "verifier": proposal.verifier,
                "effects": [
                    e.model_copy(
                        update={"needs_operator_confirmation": False}
                    ).model_dump(mode="json", exclude_defaults=True)
                    for e in proposal.effects
                ],
            }
        )
    except VerifyRunError:
        return None


def coverage_from_recorded(faults: list[FaultResult], cfg: Any) -> Any:
    """Coverage of the recorded-state faults, in the fault gate's format.

    A recorded state can't hold a wrong value written on top of the right
    record or a write that lands late, so ``wrong_value`` and ``delayed``
    count as applicable and not killed. An admission policy refuses this
    kind by default.
    """

    from openadapt_flow.fault_gate import (
        SUITE_ID,
        SUITE_VERSION,
        ClassCoverage,
        CoverageRecord,
        check_digest,
    )

    classes = {
        name: ClassCoverage()
        for name in (
            "wrong_value",
            "wrong_record",
            "unrelated_edit",
            "partial",
            "duplicate",
            "missing",
            "delayed",
        )
    }
    for name in ("wrong_value", "delayed"):
        classes[name].applicable = 1
    cases: list[dict[str, Any]] = []
    clean_pass = True
    for result in faults:
        if result.correct:
            clean_pass = clean_pass and result.ok
            continue
        mapped = _RECORDED_CLASS.get(result.fault)
        if mapped is None:
            continue
        classes[mapped].applicable += 1
        if result.ok:
            classes[mapped].killed += 1
        cases.append(
            {
                "fault": mapped,
                "detail": result.detail,
                "applicable": True,
                "result": "killed" if result.ok else result.as_dict()["result"],
                "outcome": "",
                "checked": {},
            }
        )
    return CoverageRecord(
        check_sha256=check_digest(cfg),
        suite={"id": SUITE_ID, "version": SUITE_VERSION},
        test_copy="recorded_states",
        claims=["delta", "frame"],
        clean_pass=clean_pass,
        classes=classes,
        killed=sum(c.killed for c in classes.values()),
        applicable=sum(c.applicable for c in classes.values()),
        cases=cases,
    )


def gate_on_database(proposal: Proposal, db_path: Path, cfg: Any) -> Optional[Any]:
    """Run the fault gate on a copy of ``db_path``, the saved row removed.

    Needs a target table whose rows carry an ``id``; otherwise the gate
    can't address the saved row and the recorded-state coverage stands.
    """

    from openadapt_flow.fault_gate import SqliteCopy, run_gate

    if cfg is None:
        return None
    target = next((s for s in proposal.search.surfaces if s.is_target), None)
    if (
        target is None
        or not target.source.startswith("table ")
        or not target.target
        or "id" not in target.target
    ):
        return None
    table = target.source.split(" ", 1)[1].split(",", 1)[0]
    copy_ = SqliteCopy(db_path, table, target.target, saved_key=target.target["id"])
    return run_gate(cfg, proposal.params, copy_)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

_HEADER_WORKING = """\
# Record check built by `openadapt-flow scaffold-verifier` from the reads the
# app made after the save. It caught every injected bad write in its fault test
# and passed the clean save ({proof}). It is NOT approved: a person must
#   - confirm each read is the system of record, with its own read-only
#     credential (the recording's reads used the browser's sign-in);
#   - check that each {{param: ...}} is the input that should fill that field;
#   - delete every `needs_operator_confirmation: true` line.
# verify-run refuses this file, and qualify reports a problem, until then.
"""

_HEADER_DRAFT = """\
# DRAFT record check from `openadapt-flow scaffold-verifier`. It is NOT working:
# its fault test found misses (listed below and in {proof_file}). Fix the reads
# or add the missing ones, then run scaffold-verifier into a new output
# directory. An existing generation is left unchanged.
#
{misses}
#
# verify-run refuses this file until every `needs_operator_confirmation: true`
# line is gone; do not remove them while misses remain.
"""


def render(proposal: Proposal) -> str:
    import yaml

    doc = {
        "schema_version": "openadapt.verify/v1",
        "verifier": proposal.verifier,
        "effects": [
            effect.model_dump(mode="json", exclude_defaults=True)
            | {"needs_operator_confirmation": True}
            for effect in proposal.effects
        ],
    }
    proof = "recorded-state faults"
    if proposal.live is not None:
        proof += f" and the {proposal.live.get('fixture')} fault suite"
    if proposal.working:
        header = _HEADER_WORKING.format(proof=proof)
    else:
        misses = (
            "\n".join(f"# MISS: {m}" for m in proposal.misses)
            or "# MISS: no read found"
        )
        header = _HEADER_DRAFT.format(proof_file=PROOF_NAME, misses=misses)
    return header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)


def write(
    proposal: Proposal,
    out_dir: Path,
    *,
    generation: Optional[VerifierGeneration] = None,
) -> tuple[Path, Path]:
    """Write the proposed check and its proof; return both paths.

    The fault gate's coverage record goes beside them (``check_coverage.json``).
    An output directory that already holds a verifier generation is refused
    before either file changes. ``generation`` is the caller's pre-write
    snapshot, so sibling files from the same command are not a prior result.
    """

    from openadapt_flow.scaffold_verifier import publish_generation

    publish_generation(out_dir, generation)
    out_dir.mkdir(parents=True, exist_ok=True)
    check = out_dir / PROPOSED_NAME
    proof = out_dir / PROOF_NAME
    # Sealed in memory when ``out_dir`` is an encrypted recording or bundle.
    _sealed.write_text(check, render(proposal))
    _sealed.write_text(
        proof,
        json.dumps(proposal.proof(), indent=2, sort_keys=True, default=str) + "\n",
    )
    if proposal.coverage is not None:
        from openadapt_flow.fault_gate import COVERAGE_FILE

        _sealed.write_text(
            out_dir / COVERAGE_FILE,
            json.dumps(
                proposal.coverage.model_dump(mode="json"), indent=2, sort_keys=True
            )
            + "\n",
        )
    return check, proof


def summary(proposal: Proposal, check: Path, proof: Path) -> str:
    """What the operator sees: status, reads, faults, misses, next step."""

    lines: list[str] = []
    status = "WORKING (not approved)" if proposal.working else "DRAFT (not working)"
    lines.append(f"Record check: {status}")
    for item in proposal.proof()["reads"]:
        lines.append(f"  read {item['surface']}: {item['source']} -> {item['role']}")
    caught = sum(1 for r in proposal.faults if r.ok and not r.correct)
    bad = sum(1 for r in proposal.faults if not r.correct)
    lines.append(
        f"Fault test: {caught} of {bad} bad writes caught; clean save "
        + ("passed" if all(r.ok for r in proposal.faults if r.correct) else "STOPPED")
    )
    if proposal.live is not None:
        lines.append(
            f"Live fault suite ({proposal.live.get('fixture')}): "
            + ("passed" if proposal.live.get("passed") else "FAILED")
        )
    for miss in proposal.misses:
        lines.append(f"  MISS: {miss}")
    if proposal.identity is not None:
        ident = proposal.identity
        lines.append(
            f"Identity checks: {ident['armed_before']} of {ident['applicable']} "
            f"clicks armed now; {ident['armed_after']} with the proposed evidence"
        )
    lines.append(f"Wrote {check} and {proof}")
    if proposal.working:
        lines.append(
            "Next: a person reviews it and deletes each "
            "`needs_operator_confirmation: true` line, then "
            "`openadapt-flow qualify <bundle> --verify " + check.name + "`."
        )
    else:
        lines.append(
            "Next: fix the misses above, then run scaffold-verifier into a new "
            "output directory. An existing generation is left unchanged."
        )
    return "\n".join(lines)
