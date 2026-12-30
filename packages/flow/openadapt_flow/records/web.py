"""Read typed rows from a web page: the EXTRACT step's reader.

:func:`extract_records` runs an :class:`~openadapt_flow.records.schema.ExtractStepSpec`
against a browser backend and returns an
:class:`~openadapt_flow.records.schema.ExtractResult`. It reuses the list
walk in :mod:`openadapt_flow.runtime.list_source`: :class:`WebPageReader` and
:class:`WebPager` are its web page reader and pager.

It stops (:class:`ExtractHalt`) rather than return rows it cannot stand
behind: a missing or repeated table, a merged row it was not told about, a
page check that does not hold, an empty list the page does not call empty, a
printed total that the rows do not add up to. It makes no model call and no
network call, and sends no input except the click on a declared next-page
control, which runs while the page is held from sending any write.

Halt messages name fields, rows and reasons, never the values read.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from openadapt_flow.backend import PageRecordsBackend, StructuralResolutionRefused
from openadapt_flow.records.read import channel_read, combine_reads
from openadapt_flow.records.schema import (
    ChannelRead,
    Completeness,
    ExtractResult,
    ExtractStepSpec,
    FieldRead,
    FieldSpec,
    PageFieldSource,
    RecordRead,
    SealRef,
)

__all__ = [
    "ExtractHalt",
    "WebPageReader",
    "WebPager",
    "extract_page",
    "extract_records",
]

#: Two reads this far apart must be identical before one is used.
SETTLE_S = 0.15

_WHY = {
    "bad_selector": "a selector is not valid CSS",
    "heading_repeated": "a column heading appears more than once in the table",
    "label_ambiguous": "the label appears more than once in the record",
    "merged_cells": "the table has cells that span rows",
    "merged_heading": "the table has merged headings",
    "not_displayed": "the value is in the page but not displayed",
    "page_busy": "the page still says it is loading",
    "page_changed": "the page kept changing while it was read",
    "page_unreadable": "the page or frame could not be read",
    "password_field": "the value is in a password field",
    "record_ambiguous": "more than one element matches the record",
    "record_not_found": "the record is not on the page",
    "rows_nested": "one record element contains another",
    "selector_ambiguous": "the selector matches more than one element in a row",
    "several_controls": "the value has more than one form control",
    "table_ambiguous": "more than one table has these column headings",
    "table_not_found": "no table has these column headings",
    "too_many_rows": "the page has more rows than the limit",
    "unexpected_row": "a row does not match the column headings",
}


class ExtractHalt(Exception):
    """The page could not be read into rows that can be relied on."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def _plan(spec: ExtractStepSpec) -> dict[str, Any]:
    return {
        "rows": spec.rows,
        "row_selector": spec.row_selector,
        "sources": {k: v.model_dump(mode="json") for k, v in spec.sources.items()},
        "checks": [check.selector for check in spec.checks],
        "total": spec.total.selector if spec.total else None,
        "empty_text": spec.empty_text,
        "max_rows": spec.max_rows,
    }


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _collapsed(text: str) -> str:
    return " ".join(text.split())


class WebPageReader:
    """:class:`~openadapt_flow.runtime.list_source.PageReader` for a web page.

    ``read_page`` returns the raw text of each field; ``reads`` keeps the
    judged :class:`FieldRead` of every row, by the row's place in the read.
    """

    def __init__(
        self,
        backend: PageRecordsBackend,
        spec: ExtractStepSpec,
        params: Mapping[str, object],
        *,
        timeout_s: float,
        step_seal: Optional[SealRef] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._backend = backend
        self._spec = spec
        self._timeout_s = timeout_s
        self._seal = step_seal
        self._sleep = sleep
        self._plan = _plan(spec)
        try:
            self._expected = [check.expected(params) for check in spec.checks]
        except KeyError as exc:
            raise ExtractHalt(
                "check_parameter_missing", f"no value for parameter {exc.args[0]!r}"
            ) from None
        self.page_digest: Optional[str] = None
        self.digests: list[str] = []
        self.hidden_rows = 0
        self.total: Optional[int] = None
        self.page_reads: list[tuple[FieldRead, ...]] = []
        #: Set by the pager: the page must differ from this one.
        self.changed_from: Optional[str] = None

    def _settled(self) -> dict[str, Any]:
        """The page, once two reads in a row are identical and usable."""

        deadline = time.monotonic() + self._timeout_s
        prior: Optional[str] = None
        why = "page_unreadable"
        field: Optional[str] = None
        while True:
            try:
                found = self._backend.read_page_records(
                    self._plan, self._spec.frame_path
                )
            except StructuralResolutionRefused:
                raise ExtractHalt(
                    "page_unreadable", "the frame path matches more than one frame"
                ) from None
            digest = _digest(found) if found is not None else None
            if found is None:
                why, field = "page_unreadable", None
            elif found.get("error"):
                why, field = str(found["error"]), found.get("field")
            elif digest == self.changed_from:
                why, field = "page_not_advanced", None
            elif digest != prior:
                why, field = "page_changed", None
            elif self._not_ready(found):
                # Still showing another record, or no rows yet. It may be
                # loading; the checks below say what is wrong if it stays so.
                why, field = "not_ready", None
            else:
                self.page_digest = digest
                return found
            if time.monotonic() >= deadline:
                if why == "not_ready" and found is not None:
                    self.page_digest = digest
                    return found  # refused below, with its own reason
                if why == "page_not_advanced":
                    raise ExtractHalt(
                        "pager_stalled",
                        "the page did not change after the next-page click",
                    )
                where = f" (field {field!r})" if field else ""
                raise ExtractHalt(why, _WHY.get(why, why) + where)
            prior = digest
            self._sleep(SETTLE_S)

    def _not_ready(self, found: Mapping[str, Any]) -> bool:
        return self._check_problem(found) is not None or self._unexplained_empty(found)

    def _unexplained_empty(self, found: Mapping[str, Any]) -> bool:
        """No rows, and neither the empty text nor a printed total of 0."""

        if found["rows"] or found["empty"]:
            return False
        numbers = self._printed_totals(found)
        return numbers != {"0"}

    def _printed_totals(self, found: Mapping[str, Any]) -> set[str]:
        total, texts = self._spec.total, found["total"]
        if total is None or texts is None or len(texts) != 1:
            return set()
        text = _collapsed(texts[0])
        return {m.group(1).replace(",", "") for m in re.finditer(total.pattern, text)}

    def _check_problem(self, found: Mapping[str, Any]) -> Optional[str]:
        for i, (check, expected) in enumerate(zip(self._spec.checks, self._expected)):
            texts = found["checks"][i]
            if texts is None or len(texts) != 1:
                return f"page check {i + 1} needs exactly one element on the page"
            lines = [texts[0]] if check.match == "equals" else texts[0].split("\n")
            held = expected in [_collapsed(line) for line in lines]
            if not held:
                return f"page check {i + 1} does not show the expected text"
        return None

    def _read_total(self, found: Mapping[str, Any]) -> None:
        if self._spec.total is None:
            return
        numbers = self._printed_totals(found)
        if len(numbers) != 1:
            raise ExtractHalt("total_not_found", "the page total could not be read")
        digits = numbers.pop()
        if not re.fullmatch(r"[0-9]+", digits):
            raise ExtractHalt("total_not_found", "the page total is not a number")
        if self.total is not None and self.total != int(digits):
            raise ExtractHalt("total_changed", "the page total changed between pages")
        self.total = int(digits)

    def _field(
        self, spec: FieldSpec, source: PageFieldSource, shown: Mapping[str, Any]
    ) -> FieldRead:
        text = shown.get("text")
        raw = None if text is None else str(text)
        read: ChannelRead
        if raw and raw.strip() and source.pattern is not None:
            match = re.fullmatch(source.pattern, _collapsed(raw))
            if match is None:
                # Keep what was there; it is not a value.
                read = ChannelRead(channel="structure", raw=raw)
            else:
                read = channel_read(spec, "structure", match.group(1))
        else:
            read = channel_read(spec, "structure", raw)
        proof = self._spec.record_schema.proof_for(spec.name)
        judged = combine_reads(
            spec, [read], proof=proof, seal=self._seal if proof.seal else None
        )
        if shown.get("struck"):
            reasons = [judged.review_reason, "the text is struck through"]
            judged = judged.model_copy(
                update={
                    "needs_review": True,
                    "review_reason": "; ".join(r for r in reasons if r),
                }
            )
        return judged

    def read_page(self) -> list[dict[str, str]]:
        found = self._settled()
        problem = self._check_problem(found)
        if problem is not None:
            raise ExtractHalt("page_check_failed", problem)
        if self._unexplained_empty(found):
            if found.get("missing"):
                raise ExtractHalt("table_not_found", _WHY["table_not_found"])
            raise ExtractHalt(
                "empty_not_stated",
                "there are no rows and the page does not say the list is empty",
            )
        total = self._spec.total
        for text in found["extra"]:
            if total is None or not re.search(total.pattern, text):
                raise ExtractHalt("unexpected_row", _WHY["unexpected_row"])
        self._read_total(found)
        self.hidden_rows += int(found["hidden"])
        assert self.page_digest is not None
        self.digests.append(self.page_digest)
        self.page_reads = []
        above: dict[str, Mapping[str, Any]] = {}
        out: list[dict[str, str]] = []
        for number, row in enumerate(found["rows"], start=1):
            reads = []
            for spec in self._spec.record_schema.fields:
                source = self._spec.sources[spec.name]
                shown = row[spec.name]
                if source.fill_down:
                    if (shown.get("text") or "").strip():
                        above[spec.name] = shown
                    else:
                        shown = above.get(spec.name, shown)
                reads.append(self._field(spec, source, shown))
            if self._spec.on_review != "continue":
                for read in reads:
                    if read.needs_review:
                        raise ExtractHalt(
                            "value_needs_review",
                            f"row {number}, field {read.field!r}: {read.review_reason}",
                        )
            self.page_reads.append(tuple(reads))
            out.append(
                {
                    read.field: read.reads[0].raw or ""
                    for read in reads
                    # A value that did not parse can't identify a record.
                    if read.reads[0].normalized is not None
                }
            )
        return out


class WebPager:
    """:class:`~openadapt_flow.runtime.list_source.Pager` for a web page."""

    def __init__(
        self,
        backend: Any,
        spec: ExtractStepSpec,
        reader: WebPageReader,
        authorize: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self._backend = backend
        self._spec = spec
        self._reader = reader
        self._authorize = authorize
        self.ended: Completeness = "visible_page"

    def next_page(self) -> bool:
        control = self._spec.next_page
        if control is None:
            return False
        # iterate_list asks for the next page once a page's rows are out.
        found = self._backend.page_control(
            control.role, control.name, self._spec.frame_path
        )
        if found is None:
            raise ExtractHalt(
                "pager_unusable", "the next-page control could not be used"
            )
        if found["count"] > 1:
            raise ExtractHalt(
                "pager_ambiguous", "more than one next-page control has this name"
            )
        if found["count"] == 0:
            if control.absent_on_last_page:
                self.ended = "paged_to_end"
            elif self._reader.total is None:
                raise ExtractHalt(
                    "pager_missing", "the next-page control is not on the page"
                )
            return False  # with a total, the count decides
        if not found["enabled"]:
            self.ended = "paged_to_end"
            return False
        if self._authorize is not None:
            refusal = self._authorize()
            if refusal is not None:
                raise ExtractHalt("not_authorized", refusal)
        x, y = found["point"]
        fence = getattr(self._backend, "write_fence", None)
        self._reader.changed_from = self._reader.page_digest
        with fence() if callable(fence) else contextlib.nullcontext() as report:
            if report is not None and report.refusal is not None:
                raise ExtractHalt("pager_unusable", report.refusal)
            self._backend.click(x, y)
        if report is not None and report.attempts:
            raise ExtractHalt(
                "pager_writes", "the next-page control tried to send a write"
            )
        return True


def extract_page(
    backend: Any,
    spec: ExtractStepSpec,
    *,
    params: Optional[Mapping[str, object]] = None,
    timeout_s: float = 10.0,
) -> ExtractResult:
    """Read only the page that is showing. Sends no input.

    The printed total is not compared, because it may count other pages.
    ``completeness`` is always ``visible_page``.
    """

    one = spec.model_copy(update={"next_page": None, "total": None})
    return extract_records(backend, one, params=params, timeout_s=timeout_s)


def extract_records(
    backend: Any,
    spec: ExtractStepSpec,
    *,
    params: Optional[Mapping[str, object]] = None,
    run_id: Optional[str] = None,
    timeout_s: float = 10.0,
    authorize: Optional[Callable[[], Optional[str]]] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> ExtractResult:
    """Read every row ``spec`` names, following its pages.

    Args:
        backend: A browser backend (:class:`PageRecordsBackend`).
        spec: What to read and what must hold.
        params: Values for the page checks' ``{parameters}``.
        run_id: The run these rows belong to; a new id when unset.
        timeout_s: How long each page may take to become readable.
        authorize: Called before each next-page click; a string refuses it.
        sleep: For tests.

    Raises:
        ExtractHalt: The rows could not be relied on. Nothing is returned.
    """

    # The walk imports the schema; import it late to keep this module light.
    from openadapt_flow.runtime.list_source import (
        ListHalt,
        ListLimits,
        ListWalk,
        iterate_list,
    )

    if not isinstance(backend, PageRecordsBackend):
        raise ExtractHalt(
            "no_page_structure", "this surface has no page structure to read"
        )
    run = run_id or uuid.uuid4().hex
    schema = spec.record_schema
    reader = WebPageReader(
        backend,
        spec,
        params or {},
        timeout_s=timeout_s,
        step_seal=SealRef(run_id=run),
        sleep=sleep,
    )
    pager = WebPager(backend, spec, reader, authorize)
    walk = ListWalk()
    rows: list[RecordRead] = []
    if spec.rows == "single":
        reader.read_page()
        rows = [_record(spec, reader.page_reads[0], run)]
        walk.pages = 1
    else:
        # iterate_list yields each new row in page order and skips repeats, so
        # the judged reads are matched by the same key it returns.
        try:
            for row in iterate_list(
                reader,
                pager,
                schema,
                limits=ListLimits(max_pages=spec.max_pages, max_rows=spec.max_rows),
                walk=walk,
            ):
                rows.append(_record(spec, _reads_for(reader, row, schema), run))
        except ListHalt as exc:
            raise ExtractHalt(
                exc.reason, _LIST_WHY.get(exc.reason, exc.reason)
            ) from None
    if walk.duplicates_skipped and reader.total is None:
        raise ExtractHalt(
            "identity_not_unique", "two rows are identical, so rows can't be counted"
        )
    completeness = pager.ended
    if reader.total is not None:
        if reader.total != len(rows):
            raise ExtractHalt(
                "total_mismatch",
                f"the page says {reader.total} rows and {len(rows)} were read",
            )
        completeness = "counted"
    return ExtractResult(
        schema_name=schema.name,
        schema_version=schema.version,
        rows=tuple(rows),
        pages=walk.pages,
        completeness=completeness,
        page_total=reader.total,
        hidden_rows=reader.hidden_rows,
        content_sha256=_digest(reader.digests),
    )


#: The list walk's own messages can quote a row's identity; these don't.
_LIST_WHY = {
    "row_identity_missing": "a row has no value for an identity field",
    "duplicate_identity_conflict": "two rows share an identity but differ",
    "page_cap_reached": "the list has more pages than max_pages",
    "row_cap_reached": "the list has more rows than max_rows",
    "pager_stalled": "a page showed no new rows after the next-page click",
}


def _reads_for(reader: WebPageReader, row: Any, schema: Any) -> tuple[FieldRead, ...]:
    from openadapt_flow.runtime.list_source import row_key

    for reads in reader.page_reads:
        raw = {
            r.field: r.reads[0].raw or ""
            for r in reads
            if r.reads[0].normalized is not None
        }
        if row_key(raw, schema) == row.key:
            return reads
    raise ExtractHalt("page_changed", _WHY["page_changed"])


def _record(
    spec: ExtractStepSpec, reads: tuple[FieldRead, ...], run_id: str
) -> RecordRead:
    schema = spec.record_schema
    values = {read.field: read.value for read in reads}
    record = RecordRead(
        schema_name=schema.name,
        schema_version=schema.version,
        record_key="|".join(values[name] or "" for name in schema.identity_fields),
        run_id=run_id,
        read_at=datetime.now(timezone.utc).isoformat(),
        fields=reads,
    )
    record.check_against(schema)
    return record
