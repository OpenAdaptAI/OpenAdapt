"""What one kind of incoming work looks like, as data.

An :class:`ExpectedWorkSpec` (YAML or JSON) names the arrival list's columns,
how each value compares, which values find the record in the destination, and
when the work is due. The engine knows nothing about any application or form:
a new domain is a new spec, never new code.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Hashable, Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from openadapt_flow.runtime.effects.readback_values import (
    Comparison,
    ReadSource,
    ValueKind,
    compare_value,
    normalize_value,
)

FieldKind = Literal["text", "code", "date", "amount"]
DateOrder = Literal["dmy", "mdy"]

_VALUE_KIND: dict[str, ValueKind] = {
    "text": "text",
    "code": "code",
    "date": "date",
    "amount": "currency",
}


class ExpectedWorkError(ValueError):
    """The spec or an input file can't be used. Nothing was reconciled."""


class _UniqueKeyLoader(yaml.SafeLoader):  # type: ignore[misc, unused-ignore]
    """``SafeLoader`` that refuses a mapping with the same key twice."""

    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Hashable, Any]:
        # Merging (``<<``) rewrites the node with overridden names in it twice,
        # and could hide a check, so a spec can't use it.
        seen: set[Hashable] = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise yaml.constructor.ConstructorError(
                    None, None, "a merge key (<<) can't be used", key_node.start_mark
                )
            key = self.construct_object(key_node, deep=True)
            if not isinstance(key, Hashable):
                continue  # refused by the base class
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"{key!r} is given twice", key_node.start_mark
                )
            seen.add(key)
        made: dict[Hashable, Any] = super().construct_mapping(node, deep)
        return made


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ValueSpec(_Closed):
    """One value on both sides: where it is, and how it compares."""

    #: The value's name in the report, and its column in the arrival list
    #: unless ``arrival_field`` says otherwise.
    name: str = Field(min_length=1, max_length=80)
    kind: FieldKind = "text"
    arrival_field: Optional[str] = None
    destination_field: Optional[str] = None
    #: How each side writes a numeric date. Undeclared, ``03/04/2026`` reads
    #: two ways and confirms nothing.
    arrival_date_order: Optional[DateOrder] = None
    destination_date_order: Optional[DateOrder] = None

    @property
    def arrival_column(self) -> str:
        return self.arrival_field or self.name

    @property
    def destination_column(self) -> str:
        return self.destination_field or self.name

    def arrival_form(self, value: Optional[str]) -> Optional[str]:
        """The arrival's value normalized for its kind; None if unusable."""

        return self._form(value, self.arrival_date_order)

    def destination_form(self, value: Optional[str]) -> Optional[str]:
        return self._form(value, self.destination_date_order)

    def _form(self, value: Optional[str], order: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return normalize_value(value, _VALUE_KIND[self.kind], date_order=order)

    def compare(
        self, observed: str, expected: str, source: ReadSource = "structure"
    ) -> Comparison:
        """The destination's value against the arrival's, each read in its own
        side's date order."""

        if self.kind == "date":
            iso = self.arrival_form(expected)
            if iso is None:
                return "ambiguous"
            expected = iso
        return compare_value(
            observed,
            expected,
            kind=_VALUE_KIND[self.kind],
            source=source,
            date_order=self.destination_date_order,
        )


class FieldSpec(ValueSpec):
    """A value the destination record must show."""

    #: False: shown in the report when it differs, but never blocks.
    required: bool = True


class DestinationSpec(_Closed):
    """The columns of a destination record that aren't compared values."""

    record_id_field: str = Field(min_length=1)
    #: When the record was made. A record older than the arrival was there
    #: already.
    created_at_field: Optional[str] = None


class ExpectedWorkSpec(_Closed):
    schema_version: Literal["openadapt.expected-work/v1"]
    title: str = Field(min_length=1, max_length=120)
    id_field: str = Field(min_length=1)
    #: Every one of these must match for a record to be the arrival's record.
    match_keys: tuple[ValueSpec, ...] = Field(min_length=1, max_length=8)
    fields: tuple[FieldSpec, ...] = Field(min_length=1, max_length=64)
    destination: DestinationSpec
    received_at_field: Optional[str] = None
    deadline_field: Optional[str] = None
    #: Used only when there is no ``deadline_field``.
    deadline_hours: Optional[float] = Field(default=None, gt=0, le=87_600)
    status_field: Optional[str] = None
    closed_values: tuple[str, ...] = ()
    repeat_of_field: Optional[str] = None
    owner_field: Optional[str] = None
    #: The time zone of times written without one.
    timezone: str = "UTC"

    @model_validator(mode="after")
    def _consistent(self) -> "ExpectedWorkSpec":
        for group, values in (("match_keys", self.match_keys), ("fields", self.fields)):
            names = [v.name for v in values]
            if len(set(names)) != len(names):
                raise ValueError(f"{group}: a name is used twice")
        if not [f for f in self.fields if f.required]:
            raise ValueError("fields: at least one field must be required")
        if (self.deadline_field is None) == (self.deadline_hours is None):
            raise ValueError("give deadline_field or deadline_hours, one of them")
        if self.deadline_hours is not None and self.received_at_field is None:
            raise ValueError("deadline_hours needs received_at_field")
        if (self.status_field is None) != (not self.closed_values):
            raise ValueError("status_field and closed_values go together")
        self.tz()
        return self

    @classmethod
    def load(cls, path: str | Path) -> "ExpectedWorkSpec":
        """Read a YAML or JSON (``.json``) spec. A name given twice in one
        mapping is refused: only the last would count, so a check could
        vanish without a word."""

        try:
            text = Path(path).read_text(encoding="utf-8-sig")
            raw = (
                parse_json(text)
                if Path(path).suffix.lower() == ".json"
                else yaml.load(text, Loader=_UniqueKeyLoader)  # a SafeLoader
            )
            return cls.model_validate(raw)
        except (OSError, ValueError, RecursionError, yaml.YAMLError) as exc:
            raise ExpectedWorkError(f"spec {path}: {exc}") from exc

    @classmethod
    def model_validate_json(
        cls, json_data: str | bytes | bytearray, **options: Any
    ) -> "ExpectedWorkSpec":
        """As in pydantic, but a name given twice at any level is refused, as
        :meth:`load` does."""

        try:
            parse_json(json_data)
        except (ValueError, RecursionError) as exc:
            raise ExpectedWorkError(f"spec: {exc}") from exc
        return super().model_validate_json(json_data, **options)

    def tz(self) -> tzinfo:
        if self.timezone.upper() == "UTC":
            return timezone.utc
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"timezone {self.timezone!r} is not known") from exc

    def moment(
        self, value: Optional[str], *, end_of_day: bool = False
    ) -> Optional[datetime]:
        """An ISO 8601 time as an aware UTC datetime, or None when it doesn't
        read as one. A bare date is its first moment, or its last with
        ``end_of_day`` (work due on a day is due by the end of it)."""

        if value is None:
            return None
        text = value.strip()
        try:
            iso = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
            found = datetime.fromisoformat(iso)
            if is_bare_date(text) and end_of_day:
                found = datetime.combine(found.date(), time.max)
            if found.tzinfo is None:
                found = found.replace(tzinfo=self.tz())
            return found.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            return None

    def received_at(
        self, arrival: Mapping[str, Any], *, end_of_day: bool = False
    ) -> Optional[datetime]:
        if self.received_at_field is None:
            return None
        return self.moment(
            as_text(arrival.get(self.received_at_field)), end_of_day=end_of_day
        )

    def deadline(self, arrival: Mapping[str, Any]) -> Optional[datetime]:
        """When the work is due; None when the arrival doesn't say."""

        if self.deadline_field is not None:
            return self.moment(
                as_text(arrival.get(self.deadline_field)), end_of_day=True
            )
        received = self.received_at(arrival)
        if received is None or self.deadline_hours is None:
            return None
        return received + timedelta(hours=self.deadline_hours)


def is_bare_date(text: str) -> bool:
    try:
        date.fromisoformat(text.strip())
    except ValueError:
        return False
    return True


def as_text(value: Any) -> Optional[str]:
    """A scalar as text; None for null, blank text, a list or an object."""

    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    return text if text.strip() else None


def _no_repeated_names(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("an object names the same field twice")
    return out


def _not_a_number(text: str) -> Any:
    raise ValueError(f"{text} is not a JSON value")


def parse_json(text: str | bytes | bytearray) -> Any:
    """JSON with decimals kept as written (``250.10`` stays ``250.10``)."""

    return json.loads(
        text,
        parse_float=str,
        parse_constant=_not_a_number,
        object_pairs_hook=_no_repeated_names,
    )


def parse_rows(
    body: bytes, *, name: str, wrapper: str
) -> tuple[list[Any], dict[str, Any]]:
    """The rows of a JSON list, a ``{wrapper: [...]}`` object or JSON Lines
    (by the ``.jsonl`` suffix), with the wrapper object's other values. One
    unreadable row refuses the file: a dropped row would be lost work."""

    extra: dict[str, Any] = {}
    rows: Any
    try:
        text = body.decode("utf-8-sig")
        if name.lower().endswith((".jsonl", ".ndjson")):
            rows = []
            for number, line in enumerate(text.split("\n"), start=1):
                if line.strip():
                    try:
                        rows.append(parse_json(line))
                    except ValueError as exc:
                        raise ValueError(f"line {number}: {exc}") from exc
        else:
            rows = parse_json(text)
            if isinstance(rows, dict):
                extra = {k: v for k, v in rows.items() if k != wrapper}
                rows = rows.get(wrapper)
    except (ValueError, RecursionError) as exc:
        raise ExpectedWorkError(f"{name}: {exc}") from exc
    if not isinstance(rows, list):
        raise ExpectedWorkError(f"{name}: expected a list, or {wrapper!r} with a list")
    for number, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ExpectedWorkError(f"{name}: item {number} is not an object")
    return rows, extra


def load_rows(path: str | Path, *, wrapper: str) -> list[dict[str, Any]]:
    try:
        body = Path(path).read_bytes()
    except OSError as exc:
        raise ExpectedWorkError(f"{path}: {exc.strerror or exc}") from exc
    return parse_rows(body, name=Path(path).name, wrapper=wrapper)[0]


def lookup_keys(
    spec: ExpectedWorkSpec, arrival: Mapping[str, Any]
) -> Optional[dict[str, str]]:
    """The arrival's key values, or None when one is blank or unreadable: a
    blank key must never match a blank record."""

    out: dict[str, str] = {}
    for key in spec.match_keys:
        value = as_text(arrival.get(key.arrival_column))
        if value is None or key.arrival_form(value) is None:
            return None
        out[key.name] = value
    return out


def column(record: Mapping[str, Any], name: str) -> Optional[str]:
    """One column as text: the exact name, else a dotted path of objects."""

    if name in record:
        return as_text(record[name])
    value: Any = record
    for part in name.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return None
        value = value[part]
    return as_text(value)
