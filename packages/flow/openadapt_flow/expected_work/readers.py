"""Read-only looks at the destination. Nothing here can change it.

A reader takes one arrival's lookup keys and says what the destination holds:

- ``found``: exactly one record has the keys;
- ``not_found``: none does;
- ``duplicate``: more than one does;
- ``ambiguous``: the read can't say which record is the arrival's;
- ``unreachable``: the read failed or was partial. Never ``not_found``.

There is no write method on the protocol or on any reader.
:class:`ReadOnlyHttpReader` refuses every method but ``GET`` and ``HEAD``
before a request leaves the process.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional, Protocol
from urllib.parse import parse_qsl, urlsplit

from openadapt_flow.expected_work.spec import (
    ExpectedWorkError,
    ExpectedWorkSpec,
    as_text,
    column,
    is_bare_date,
    parse_json,
    parse_rows,
)
from openadapt_flow.runtime.effects.readback_values import ReadSource

DestinationStatus = Literal[
    "found", "not_found", "duplicate", "ambiguous", "unreachable"
]


@dataclass(frozen=True)
class DestinationObservation:
    """What one look at the destination showed."""

    status: DestinationStatus
    #: The spec's field names, with the destination's values as text.
    fields: Mapping[str, Optional[str]] = field(default_factory=dict)
    matched_record_ids: tuple[str, ...] = ()
    #: When the destination was looked at, if known.
    observed_at: Optional[str] = None
    evidence_ref: Optional[str] = None
    evidence_sha256: Optional[str] = None
    already_present_before_arrival: bool = False
    #: When the record was made, for the engine to compare with the arrival.
    record_created_at: Optional[str] = None
    #: ``ocr`` when the values were read off pixels: look-alike characters are
    #: then unclear, never a match.
    value_source: ReadSource = "structure"
    #: The matched rows' own ids in the destination, None for a blank one. Left out, ``matched_record_ids`` are the ids themselves.
    original_record_ids: Optional[tuple[Optional[str], ...]] = None
    #: Another destination row has the same id as a matched one.
    record_id_repeated: bool = False

    @property
    def record_identities(self) -> tuple[Optional[str], ...]:
        """The ids to tell records apart by: None when blank, never a label."""

        ids: tuple[Optional[str], ...] = self.matched_record_ids
        if self.original_record_ids is not None:
            ids = self.original_record_ids
        return tuple(record_identity(value) for value in ids)


def record_identity(value: Any) -> Optional[str]:
    """A record id as it is compared everywhere; None when blank."""

    text = as_text(value)
    return None if text is None else text.strip()


class DestinationReader(Protocol):
    def read(
        self, obligation_id: str, lookup_keys: Mapping[str, str]
    ) -> DestinationObservation: ...

    def list_record_ids(self) -> Sequence[str]:
        """Every record id in the destination window. A reader that can't list
        them all raises ``NotImplementedError``."""
        ...


def _sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _keys_agree(
    spec: ExpectedWorkSpec,
    record: Mapping[str, Any],
    lookup_keys: Mapping[str, str],
    source: ReadSource,
) -> str:
    """``match``, ``mismatch`` or ``ambiguous`` over every match key. A key the
    caller didn't give, or the record doesn't show, never matches."""

    worst = "match"
    for key in spec.match_keys:
        want = lookup_keys.get(key.name)
        seen = column(record, key.destination_column)
        if want is None or seen is None:
            return "mismatch"
        answer = key.compare(seen, want, source)
        if answer == "mismatch":
            return answer
        if answer != "match":
            worst = answer
    return worst


def _values(
    spec: ExpectedWorkSpec, record: Mapping[str, Any]
) -> dict[str, Optional[str]]:
    return {f.name: column(record, f.destination_column) for f in spec.fields}


def _created_at(spec: ExpectedWorkSpec, record: Mapping[str, Any]) -> Optional[str]:
    name = spec.destination.created_at_field
    value = None if name is None else column(record, name)
    if value is None or is_bare_date(value.strip()):
        return value
    made = spec.moment(value)
    return None if made is None else made.isoformat()


def _record_ids(spec: ExpectedWorkSpec, records: Sequence[Any]) -> list[Optional[str]]:
    return [
        record_identity(column(r, spec.destination.record_id_field)) for r in records
    ]


def _repeated(ids: Sequence[Optional[str]]) -> frozenset[str]:
    """The ids that more than one row has."""

    return frozenset(
        value for value, uses in Counter(ids).items() if value is not None and uses > 1
    )


def _record_labels(raw: Sequence[Optional[str]]) -> list[str]:
    """One distinct label per row, for people to read. A blank or repeated id
    gets its row number. A label is never proof of which record a row is."""

    repeated = _repeated(raw)
    labels = []
    for number, value in enumerate(raw, start=1):
        if value is None:
            labels.append(f"(no id, row {number})")
        elif value in repeated:
            labels.append(f"{value} (row {number})")
        else:
            labels.append(value)
    if len(set(labels)) != len(labels):
        raise ExpectedWorkError("destination: record ids can't be told apart")
    return labels


class SnapshotDestinationReader:
    """A read-only export of the destination's records, held in memory."""

    def __init__(
        self,
        spec: ExpectedWorkSpec,
        records: Iterable[Mapping[str, Any]],
        *,
        observed_at: Optional[str] = None,
        complete: bool = True,
        evidence_ref: Optional[str] = None,
        evidence_sha256: Optional[str] = None,
    ) -> None:
        self._spec = spec
        self._records = tuple(records)
        self._ids = _record_ids(spec, self._records)
        self._repeated = _repeated(self._ids)
        self._labels = _record_labels(self._ids)
        self._observed_at = observed_at
        self._complete = complete
        self._ref = evidence_ref
        self._sha = evidence_sha256 or _sha256(
            json.dumps(self._records, sort_keys=True, default=str).encode()
        )
        self._index: dict[tuple[str, ...], list[int]] = {}
        #: Records with a key that is blank or reads two ways.
        self._unclear: list[int] = []
        for number, record in enumerate(self._records):
            forms = [
                key.destination_form(column(record, key.destination_column))
                for key in spec.match_keys
            ]
            if None not in forms:
                found = tuple(f for f in forms if f is not None)
                self._index.setdefault(found, []).append(number)
            else:
                self._unclear.append(number)

    @classmethod
    def load(
        cls, spec: ExpectedWorkSpec, path: str | Path
    ) -> "SnapshotDestinationReader":
        """A JSON list, JSON Lines, or ``{"records": [...]}`` with optional
        ``observed_at`` and ``complete`` (false for a cut-off export)."""

        try:
            body = Path(path).read_bytes()
        except OSError as exc:
            raise ExpectedWorkError(f"{path}: {exc.strerror or exc}") from exc
        name = Path(path).name
        records, extra = parse_rows(body, name=name, wrapper="records")
        complete = extra.get("complete", True)
        if not isinstance(complete, bool):
            raise ExpectedWorkError(f"{name}: complete must be true or false")
        return cls(
            spec,
            records,
            observed_at=as_text(extra.get("observed_at")),
            complete=complete,
            evidence_ref=name,
            evidence_sha256=_sha256(body),
        )

    def _seen(
        self,
        status: DestinationStatus,
        rows: Sequence[int] = (),
        fields: Optional[Mapping[str, Optional[str]]] = None,
        created: Optional[str] = None,
    ) -> DestinationObservation:
        return DestinationObservation(
            status=status,
            fields=fields or {},
            matched_record_ids=tuple(self._labels[n] for n in rows),
            observed_at=self._observed_at,
            evidence_ref=self._ref,
            evidence_sha256=self._sha,
            record_created_at=created,
            original_record_ids=tuple(self._ids[n] for n in rows),
            record_id_repeated=any(self._ids[n] in self._repeated for n in rows),
        )

    def read(
        self, obligation_id: str, lookup_keys: Mapping[str, str]
    ) -> DestinationObservation:
        forms = []
        for key in self._spec.match_keys:
            form = key.arrival_form(lookup_keys.get(key.name))
            if form is None:
                return self._seen("ambiguous")
            forms.append(form)
        # The index ignores separators; the full comparison doesn't
        # (12-345 and 123-45 are different codes).
        answers = {
            n: _keys_agree(self._spec, self._records[n], lookup_keys, "structure")
            for n in (*self._index.get(tuple(forms), []), *self._unclear)
        }
        rows = [n for n, answer in answers.items() if answer == "match"]
        maybe = [n for n, answer in answers.items() if answer == "ambiguous"]
        if len(rows) > 1:
            # With those that may match too: they aren't records nobody claims.
            return self._seen("duplicate", [*rows, *maybe])
        if not self._complete:
            # A cut-off export can hide the record, or a second one.
            return self._seen("unreachable", rows)
        if maybe:
            # A record whose key can't be read for sure may be this one.
            return self._seen("ambiguous", [*rows, *maybe])
        if not rows:
            return self._seen("not_found")
        record = self._records[rows[0]]
        return self._seen(
            "found",
            rows,
            _values(self._spec, record),
            _created_at(self._spec, record),
        )

    def list_record_ids(self) -> Sequence[str]:
        if not self._complete:
            raise NotImplementedError("the export is not complete")
        return tuple(self._labels)


@dataclass(frozen=True)
class ScreenView:
    """What a person would have in front of them after opening the record."""

    status: DestinationStatus
    record_ids: tuple[str, ...] = ()
    #: Values already read from the screen, by destination column.
    fields: Mapping[str, Optional[str]] = field(default_factory=dict)
    #: The screen's visible text, one field per line (``Label: value``).
    text: str = ""
    screenshot: Optional[bytes] = None
    observed_at: Optional[str] = None
    evidence_ref: Optional[str] = None
    record_created_at: Optional[str] = None


#: Opens the saved record afresh and returns what is on screen. It gets only
#: the arrival's id and lookup keys, never the expected values, so it can't
#: echo them back.
ReopenRecord = Callable[[str, Mapping[str, str]], ScreenView]


def _labelled(text: str, label: str) -> Optional[str]:
    """The rest of the one line that starts with ``label:``. None when no line
    does, or two lines disagree."""

    pattern = re.compile(rf"^\s*{re.escape(label.strip())}\s*[:=]\s*(.*\S)\s*$", re.I)
    found = {m.group(1) for m in map(pattern.match, text.splitlines()) if m}
    return found.pop() if len(found) == 1 else None


class ScreenReopenReader:
    """Check the way a careful person does: reopen the record and look.

    ``reopen`` is supplied by the caller and must only navigate and read. The
    screen must show the arrival's own keys, so a wrong record that happens to
    be open confirms nothing.
    """

    def __init__(
        self,
        spec: ExpectedWorkSpec,
        reopen: ReopenRecord,
        *,
        labels: Optional[Mapping[str, str]] = None,
        value_source: ReadSource = "ocr",
        list_ids: Optional[Callable[[], Sequence[str]]] = None,
    ) -> None:
        self._spec = spec
        self._reopen = reopen
        #: Destination column to the label printed beside it on screen.
        self._labels = dict(labels or {})
        self._source: ReadSource = value_source
        self._list_ids = list_ids

    def read(
        self, obligation_id: str, lookup_keys: Mapping[str, str]
    ) -> DestinationObservation:
        view = self._reopen(obligation_id, dict(lookup_keys))
        shown = dict(view.fields)
        for spec in (*self._spec.match_keys, *self._spec.fields):
            name = spec.destination_column
            if name not in shown:
                shown[name] = _labelled(view.text, self._labels.get(name, name))
        status = view.status
        if status == "found" and (
            _keys_agree(self._spec, shown, lookup_keys, self._source) != "match"
        ):
            status = "ambiguous"
        body = view.screenshot
        if body is None:
            body = json.dumps(
                {"text": view.text, "fields": dict(view.fields)},
                sort_keys=True,
                default=str,
            ).encode()
        return DestinationObservation(
            status=status,
            fields=_values(self._spec, shown),
            matched_record_ids=tuple(view.record_ids),
            observed_at=view.observed_at,
            evidence_ref=view.evidence_ref,
            evidence_sha256=_sha256(body),
            record_created_at=view.record_created_at,
            value_source=self._source,
        )

    def list_record_ids(self) -> Sequence[str]:
        if self._list_ids is None:
            raise NotImplementedError("this screen has no full list of records")
        return tuple(self._list_ids())


_READ_METHODS = frozenset({"GET", "HEAD"})
#: Ways to ask a server to treat a GET as another method.
_OVERRIDE_HEADERS = frozenset(
    {"x-http-method-override", "x-http-method", "x-method-override"}
)
_OVERRIDE_PARAMS = frozenset({"_method", "x-http-method-override"})
_DEFAULT_PORTS = {"https": 443, "http": 80}


class ReadOnlyHttpReader:
    """Search an HTTP endpoint for one record, with ``GET`` and ``HEAD`` only.

    ``params`` maps each match key to the query parameter that searches by it.
    ``allowed_hosts`` lists the hosts this reader may reach (``host`` for the
    scheme's own port, else ``host:port``). Redirects are not followed.
    """

    def __init__(
        self,
        spec: ExpectedWorkSpec,
        url: str,
        *,
        params: Mapping[str, str],
        allowed_hosts: Iterable[str],
        allowed_schemes: Iterable[str] = ("https",),
        records_path: str = "",
        total_path: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 20.0,
        client: Any = None,
    ) -> None:
        if isinstance(allowed_hosts, str) or isinstance(allowed_schemes, str):
            raise TypeError("allowed_hosts and allowed_schemes are lists")
        missing = [k.name for k in spec.match_keys if k.name not in params]
        if missing:
            raise ExpectedWorkError(f"no query parameter for {', '.join(missing)}")
        self._spec = spec
        self._url = url
        self._params = {k.name: params[k.name] for k in spec.match_keys}
        self._hosts = frozenset(h.lower() for h in allowed_hosts)
        self._schemes = frozenset(s.lower() for s in allowed_schemes)
        self._records_path = records_path
        self._total_path = total_path
        self._headers = {
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            **(headers or {}),
        }
        self._timeout = timeout
        self._client = client
        self._guard("GET", url, self._params.values())

    def _guard(self, method: str, url: str, param_names: Iterable[str]) -> None:
        """Raise ``PermissionError`` unless this is a read of an allowed host."""

        if method not in _READ_METHODS:
            raise PermissionError(f"{method!r} refused: this reader only reads")
        if {h.strip().lower() for h in self._headers} & _OVERRIDE_HEADERS:
            raise PermissionError("a method override header is refused")
        if re.search(r"[\s\\\x00-\x1f\x7f]", url):
            raise PermissionError("the URL has a space, backslash or control byte")
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise PermissionError("the URL doesn't parse") from exc
        scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
        if scheme not in self._schemes or scheme not in _DEFAULT_PORTS:
            raise PermissionError(f"scheme {scheme!r} is not allowed")
        if parts.username is not None or parts.password is not None:
            raise PermissionError("a URL with a user name is refused")
        default = port is None or port == _DEFAULT_PORTS[scheme]
        if not host or not (
            f"{host}:{port or _DEFAULT_PORTS[scheme]}" in self._hosts
            or (default and host in self._hosts)
        ):
            raise PermissionError(f"host {host!r} is not allowed")
        names = {n.lower() for n, _ in parse_qsl(parts.query, keep_blank_values=True)}
        names.update(n.lower() for n in param_names)
        if names & _OVERRIDE_PARAMS:
            raise PermissionError("a method override parameter is refused")

    def request(
        self, method: str, url: str, params: Optional[Mapping[str, str]] = None
    ) -> Any:
        """Send one read. Any other method raises before anything is sent."""

        self._guard(method, url, params or {})
        import httpx

        query = httpx.URL(url)
        if params:
            query = query.copy_merge_params(dict(params))
        if self._client is not None:
            return self._client.request(
                method, str(query), headers=self._headers, follow_redirects=False
            )
        with httpx.Client(timeout=self._timeout) as client:
            return client.request(
                method, str(query), headers=self._headers, follow_redirects=False
            )

    def read(
        self, obligation_id: str, lookup_keys: Mapping[str, str]
    ) -> DestinationObservation:
        params = {self._params[name]: value for name, value in lookup_keys.items()}
        response = self.request("GET", self._url, params)
        body: bytes = response.content
        sha = _sha256(body)
        ref = f"{urlsplit(self._url).hostname}{urlsplit(self._url).path}"
        ids: list[Optional[str]] = []
        labels: list[str] = []
        repeated: frozenset[str] = frozenset()

        def seen(
            status: DestinationStatus,
            rows: Sequence[int] = (),
            fields: Optional[Mapping[str, Optional[str]]] = None,
            created: Optional[str] = None,
        ) -> DestinationObservation:
            return DestinationObservation(
                status=status,
                fields=fields or {},
                matched_record_ids=tuple(labels[n] for n in rows),
                evidence_ref=ref,
                evidence_sha256=sha,
                record_created_at=created,
                original_record_ids=tuple(ids[n] for n in rows),
                record_id_repeated=any(ids[n] in repeated for n in rows),
            )

        if response.status_code != 200:
            return seen("unreachable")
        payload = parse_json(body.decode("utf-8-sig"))
        records = _walk(payload, self._records_path)
        if not isinstance(records, list) or [
            r for r in records if not isinstance(r, dict)
        ]:
            return seen("unreachable")
        if "next" in getattr(response, "links", {}):
            return seen("unreachable")  # more pages than were read
        whole = False
        if self._total_path is not None:
            total = _walk(payload, self._total_path)
            if type(total) is not int or total != len(records):
                return seen("unreachable")
            whole = True
        ids = _record_ids(self._spec, records)
        labels, repeated = _record_labels(ids), _repeated(ids)
        agree = [
            _keys_agree(self._spec, record, lookup_keys, "structure")
            for record in records
        ]
        rows = [n for n, answer in enumerate(agree) if answer == "match"]
        if len(rows) > 1:
            return seen("duplicate", rows)
        if "ambiguous" in agree:
            return seen("ambiguous", rows)
        if len(rows) != len(records) and not whole:
            # The server returned other records too, so it may not have
            # searched by the key, and this may be one page of many.
            return seen("ambiguous", rows)
        if not rows:
            return seen("not_found")
        record = records[rows[0]]
        return seen(
            "found", rows, _values(self._spec, record), _created_at(self._spec, record)
        )

    def list_record_ids(self) -> Sequence[str]:
        raise NotImplementedError("a search by key doesn't list every record")


def _walk(value: Any, path: str) -> Any:
    for part in path.split(".") if path else ():
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value
