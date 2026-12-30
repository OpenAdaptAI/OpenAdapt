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

import hashlib
import json
import math
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from openadapt_flow.backend import (
    ActionDeliveryUncertain,
    PageRecordsBackend,
    StructuralResolutionRefused,
)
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
# A terminal control must stay settled for longer than an ordinary read.
TERMINAL_SETTLE_S = 0.6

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
        "empty_selector": spec.empty_selector,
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
        check_active: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self._backend = backend
        self._spec = spec
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ExtractHalt(
                "deadline_exceeded",
                "the extraction deadline must be positive and finite",
            )
        self._deadline = time.monotonic() + timeout_s
        self._check_active = check_active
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
        self.content_digest: Optional[str] = None
        self.pager_state: Optional[dict[str, Any]] = None
        self.prefetched: Optional[dict[str, Any]] = None
        self.digests: list[str] = []
        self.hidden_rows = 0
        self.total: Optional[int] = None
        self.page_reads: list[tuple[FieldRead, ...]] = []
        self._identity_proofs: dict[tuple[str, ...], str] = {}
        #: Set by the pager: the page must differ from this one.
        self.changed_from: Optional[str] = None

    def check_active(self) -> None:
        if self._check_active is not None and self._check_active() is not None:
            raise ExtractHalt(
                "not_authorized", "record extraction was stopped or refused"
            )
        if time.monotonic() >= self._deadline:
            raise ExtractHalt(
                "deadline_exceeded", "the record extraction deadline elapsed"
            )

    def remaining_ms(self) -> int:
        self.check_active()
        # Playwright may wait for navigation after its one click. Give that
        # single action the remaining aggregate budget, never a fresh timeout.
        return max(1, int(1000 * (self._deadline - time.monotonic())))

    def _capture(self) -> Optional[dict[str, Any]]:
        self.check_active()
        control = self._spec.next_page
        before = (
            self._backend.page_control(
                control.role, control.name, self._spec.frame_path
            )
            if control
            else None
        )
        found = self._backend.read_page_records(self._plan, self._spec.frame_path)
        after = (
            self._backend.page_control(
                control.role, control.name, self._spec.frame_path
            )
            if control
            else None
        )
        # Bracket the atomic row read with the same accessible control state.
        # This also puts the terminal control into the settled/final digest.
        if control and (before is None or before != after):
            found = None
        elif found is not None and control:
            found = dict(found, pager=after)
        if self._check_active is not None and self._check_active() is not None:
            raise ExtractHalt(
                "not_authorized", "record extraction was stopped or refused"
            )
        return found

    @staticmethod
    def _content_digest(found: dict[str, Any]) -> str:
        return _digest({key: value for key, value in found.items() if key != "pager"})

    def verify_page(self) -> None:
        """The exact settled page still holds before a pagination click."""
        found = self._capture()
        if found is None or _digest(found) != self.page_digest:
            raise ExtractHalt("page_changed", _WHY["page_changed"])
        self.check_active()

    def _settled(self, *, advancing: bool = False) -> dict[str, Any]:
        """The page, once two reads in a row are identical and usable."""

        prior: Optional[str] = None
        stable_since = time.monotonic()
        why = "page_unreadable"
        field: Optional[str] = None
        found: Optional[dict[str, Any]] = None
        digest: Optional[str] = None
        while time.monotonic() < self._deadline:
            try:
                if advancing:
                    # A delayed full-document navigation may replace this one
                    # target document while the one-shot write fence is armed.
                    # Every ancestor, frame, route, non-paging key and origin
                    # is still checked; there is no retry of the click.
                    self._backend.verify_page_records_scope(
                        self._spec.frame_path, after_paging=True
                    )
                found = self._capture()
            except StructuralResolutionRefused as exc:
                if (
                    not advancing
                    or exc.__context__ is None
                    or type(exc.__context__).__module__.split(".")[0] != "playwright"
                ):
                    raise
                found = None  # transient navigation execution context only
            digest = _digest(found) if found is not None else None
            content = self._content_digest(found) if found is not None else None
            if digest != prior:
                stable_since = time.monotonic()
            if found is None:
                why, field = "page_unreadable", None
            elif found.get("error"):
                why, field = str(found["error"]), found.get("field")
            elif content == self.changed_from:
                why, field = "page_not_advanced", None
            elif digest != prior:
                why, field = "page_changed", None
            elif self._not_ready(found):
                why, field = "not_ready", None
            elif (
                found.get("pager") is not None
                and not found["pager"].get("enabled")
                and found["pager"].get("count", 0) <= 1
                and time.monotonic() - stable_since < TERMINAL_SETTLE_S
            ):
                why, field = "page_changed", None
            else:
                self.check_active()
                self.page_digest = digest
                self.content_digest = content
                self.pager_state = found.get("pager")
                return found
            prior = digest
            remaining = self._deadline - time.monotonic()
            if remaining > 0:
                self._sleep(min(SETTLE_S, remaining))
        if self._check_active is not None and self._check_active() is not None:
            raise ExtractHalt(
                "not_authorized", "record extraction was stopped or refused"
            )
        if why == "not_ready" and found is not None:
            # Report the actual failed proof, not a successful read.
            problem = self._check_problem(found)
            if problem is not None:
                raise ExtractHalt("page_check_failed", problem)
            if found.get("missing"):
                raise ExtractHalt("table_not_found", _WHY["table_not_found"])
            raise ExtractHalt(
                "empty_not_stated",
                "there are no rows and the page does not say the list is empty",
            )
        if why == "page_not_advanced":
            raise ExtractHalt(
                "pager_stalled", "the page did not change after the next-page click"
            )
        where = f" (field {field!r})" if field else ""
        raise ExtractHalt(why, _WHY.get(why, why) + where)

    def _not_ready(self, found: Mapping[str, Any]) -> bool:
        return self._check_problem(found) is not None or self._unexplained_empty(found)

    def _unexplained_empty(self, found: Mapping[str, Any]) -> bool:
        """No rows, and neither the empty text nor a printed total of 0."""

        if found["rows"] or found["empty"]:
            return False
        numbers = self._printed_totals(found)
        return numbers != ["0"]

    def _printed_totals(self, found: Mapping[str, Any]) -> list[str]:
        total, texts = self._spec.total, found["total"]
        if total is None or texts is None or len(texts) != 1:
            return []
        text = _collapsed(texts[0])
        return [m.group(1).replace(",", "") for m in re.finditer(total.pattern, text)]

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
            # Match the displayed layout as before, but preserve the
            # exact characters inside an identity capture. Whitespace in
            # surrounding table cells is not part of the identity.
            match = re.fullmatch(source.pattern, _collapsed(raw))
            if match is None:
                read = ChannelRead(channel="structure", raw=raw)
            else:
                value = match.group(1)
                if spec.name in self._spec.record_schema.identity_fields:
                    offsets: list[int] = []
                    for word in re.finditer(r"\S+", raw):
                        if offsets:
                            offsets.append(word.start() - 1)
                        offsets.extend(range(word.start(), word.end()))
                    start, end = match.span(1)
                    if 0 <= start < end <= len(offsets):
                        value = raw[offsets[start] : offsets[end - 1] + 1]
                read = channel_read(spec, "structure", value)
        else:
            read = channel_read(spec, "structure", raw)
        proof = self._spec.record_schema.proof_for(spec.name)
        judged = combine_reads(
            spec, [read], proof=proof, seal=self._seal if proof.seal else None
        )
        if (
            spec.name in self._spec.record_schema.identity_fields
            and spec.kind in ("text", "code")
            and judged.value is not None
        ):
            judged = judged.model_copy(update={"value": read.raw})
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
        if self.prefetched is None:
            found = self._settled()
        else:
            # The pager already obtained two matching, authorized captures
            # under the fence. Re-prove the exact digest before consuming it.
            found, self.prefetched = self.prefetched, None
            self.verify_page()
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
            self.check_active()
            detail_texts = found.get("detail_texts") or []
            detail = detail_texts[number - 1] if number <= len(detail_texts) else None
            if total is not None and detail and re.search(total.pattern, detail):
                # A printed total is metadata, not the adjacent record's detail.
                row = dict(row)
                for name, source in self._spec.sources.items():
                    if source.detail_row:
                        row[name] = {"text": None}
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
            for read in reads:
                if read.needs_review and (
                    self._spec.on_review != "continue"
                    or read.field in self._spec.record_schema.identity_fields
                ):
                    raise ExtractHalt(
                        "value_needs_review",
                        f"row {number}, field {read.field!r}: {read.review_reason}",
                    )
            raw_values = {
                read.field: read.reads[0].raw or ""
                for read in reads
                # A value that did not parse can't identify a record.
                if read.reads[0].normalized is not None
            }
            from openadapt_flow.runtime.list_source import row_key

            key = row_key(raw_values, self._spec.record_schema, exact=True)
            proof = _digest([read.model_dump(mode="json") for read in reads])
            previous = self._identity_proofs.get(key)
            if previous is not None and previous != proof:
                raise ExtractHalt(
                    "duplicate_identity_conflict",
                    "two rows share an identity but differ in value or review evidence",
                )
            self._identity_proofs[key] = proof
            self.page_reads.append(tuple(reads))
            out.append(raw_values)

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

    def has_next_page(self) -> bool:
        control = self._spec.next_page
        if control is None:
            return False
        self._reader.check_active()
        self._reader.verify_page()
        found = self._reader.pager_state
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
            return False
        if not found["enabled"]:
            self.ended = "paged_to_end"
            return False
        return True

    def next_page(self) -> bool:
        control = self._spec.next_page
        if control is None or not self.has_next_page():
            return False

        fence = getattr(self._backend, "write_fence", None)
        if not callable(fence):
            raise ExtractHalt(
                "pager_unusable", "the next-page control has no write fence"
            )

        def before_click() -> None:
            if self._authorize is not None:
                refusal = self._authorize()
                if refusal is not None:
                    raise ExtractHalt(
                        "not_authorized", "pagination authorization was refused"
                    )
            self._reader.verify_page()
            self._reader.check_active()

        report = None
        try:
            with fence() as report:
                if (
                    report is None
                    or getattr(report, "refusal", True) is not None
                    or not isinstance(getattr(report, "attempts", None), list)
                ):
                    raise ExtractHalt("pager_unusable", "the write fence was not armed")
                # Binding and actionability resolution happen INSIDE the fence.
                # The backend re-proves the same target before delivering.
                self._backend.click_page_control(
                    control.role,
                    control.name,
                    self._spec.frame_path,
                    before_click,
                    self._reader.verify_page,
                    self._reader.remaining_ms,
                )
                self._reader.changed_from = self._reader.content_digest
                # Do not release the write fence until the new document or
                # in-place page is stable, different and authorized.
                next_capture = self._reader._settled(advancing=True)
        except ExtractHalt as exc:
            if report is not None and getattr(report, "attempts", []):
                raise ExtractHalt(
                    "pager_writes",
                    "the next-page control attempted a write or inadmissible navigation",
                ) from None
            if exc.reason == "deadline_exceeded":
                raise ExtractHalt(
                    "pager_stalled",
                    "the page did not prove advancement before the deadline",
                ) from None
            raise
        except ActionDeliveryUncertain:
            if report is not None and getattr(report, "attempts", []):
                raise ExtractHalt(
                    "pager_writes",
                    "the next-page control attempted an inadmissible network action",
                ) from None
            raise ExtractHalt(
                "pager_unusable", "pagination delivery was uncertain"
            ) from None
        except StructuralResolutionRefused:
            if report is not None and getattr(report, "attempts", []):
                raise ExtractHalt(
                    "pager_writes",
                    "the next-page control attempted an inadmissible network action",
                ) from None
            raise ExtractHalt(
                "pager_unusable", "the next-page control or context changed"
            ) from None
        if report.attempts:
            raise ExtractHalt(
                "pager_writes",
                "the next-page control attempted a write or inadmissible navigation",
            )
        if report.refusal is not None:
            raise ExtractHalt("pager_unusable", "the write fence could not be verified")
        try:
            self._reader.check_active()
        except ExtractHalt as exc:
            if exc.reason == "deadline_exceeded":
                # A delivered pagination action has not yet proven progress.
                # Report that distinct failure without making another capture.
                raise ExtractHalt(
                    "pager_stalled",
                    "the page did not prove advancement before the deadline",
                ) from None
            raise
        self._backend.verify_page_records_scope(self._spec.frame_path)
        self._reader.verify_page()
        self._reader.prefetched = next_capture
        return True


def extract_page(
    backend: Any,
    spec: ExtractStepSpec,
    *,
    params: Optional[Mapping[str, object]] = None,
    timeout_s: float = 10.0,
    check_active: Optional[Callable[[], Optional[str]]] = None,
) -> ExtractResult:
    """Read only the page that is showing. Sends no input.

    The printed total is not compared, because it may count other pages.
    ``completeness`` is always ``visible_page``.
    """

    one = spec.model_copy(update={"next_page": None})
    return extract_records(
        backend,
        one,
        params=params,
        timeout_s=timeout_s,
        check_active=check_active,
        _compare_total=False,
    )


def extract_records(
    backend: Any,
    spec: ExtractStepSpec,
    *,
    params: Optional[Mapping[str, object]] = None,
    run_id: Optional[str] = None,
    timeout_s: float = 10.0,
    authorize: Optional[Callable[[], Optional[str]]] = None,
    sleep: Callable[[float], None] = time.sleep,
    check_active: Optional[Callable[[], Optional[str]]] = None,
    _compare_total: bool = True,
) -> ExtractResult:
    """Read every row ``spec`` names, following its pages.

    Args:
        backend: A browser backend (:class:`PageRecordsBackend`).
        spec: What to read and what must hold.
        params: Values for the page checks' ``{parameters}``.
        run_id: The run these rows belong to; a new id when unset.
        timeout_s: Overall deadline for the complete extraction.
        authorize: Called before each next-page click; a string refuses it.
        sleep: For tests.
        check_active: Called before/after captures, actions and publication; a string refuses the extraction.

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

    if not _compare_total and spec.next_page is not None:
        raise ValueError(
            "only a single visible-page read may omit the total comparison"
        )
    if spec.next_page and spec.next_page.query_parameters and not spec.checks:
        # model_copy and developer callers can bypass Pydantic validation.
        raise ExtractHalt(
            "page_check_failed", "URL pagination needs a verified record check"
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
        check_active=check_active,
    )
    try:
        reader.check_active()
        scope_kwargs = (
            {"paging_query_parameters": spec.next_page.query_parameters}
            if spec.next_page and spec.next_page.query_parameters
            else {}
        )
        with backend.page_records_scope(spec.frame_path, **scope_kwargs):
            pager = WebPager(backend, spec, reader, authorize)
            walk = ListWalk()
            rows: list[RecordRead] = []
            if spec.rows == "single":
                try:
                    reader.read_page()
                    rows = [_record(spec, reader.page_reads[0], run)]
                    walk.pages = 1
                except ListHalt as exc:
                    raise ExtractHalt(
                        exc.reason, _LIST_WHY.get(exc.reason, exc.reason)
                    ) from None
            else:
                # iterate_list yields each new row in page order and skips repeats, so
                # the judged reads are matched by the same key it returns.
                try:
                    for row in iterate_list(
                        reader,
                        pager,
                        schema,
                        limits=ListLimits(
                            max_pages=spec.max_pages, max_rows=spec.max_rows
                        ),
                        walk=walk,
                        exact=True,
                    ):
                        rows.append(_record(spec, _reads_for(reader, row, schema), run))
                except ListHalt as exc:
                    raise ExtractHalt(
                        exc.reason, _LIST_WHY.get(exc.reason, exc.reason)
                    ) from None
            if walk.duplicates_skipped and (reader.total is None or not _compare_total):
                raise ExtractHalt(
                    "identity_not_unique",
                    "two rows are identical, so rows can't be counted",
                )
            completeness = pager.ended
            if _compare_total and reader.total is not None:
                if reader.total != len(rows):
                    raise ExtractHalt(
                        "total_mismatch",
                        f"the page says {reader.total} rows and {len(rows)} were read",
                    )
                completeness = "counted"
            reader.verify_page()
            backend.verify_page_records_scope(spec.frame_path)
            reader.check_active()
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
    except StructuralResolutionRefused:
        raise ExtractHalt(
            "page_unreadable", "the record surface, frame or document changed"
        ) from None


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
        if row_key(raw, schema, exact=True) == row.key:
            return reads
    raise ExtractHalt("page_changed", _WHY["page_changed"])


def _record(
    spec: ExtractStepSpec, reads: tuple[FieldRead, ...], run_id: str
) -> RecordRead:
    schema = spec.record_schema
    by_name = {read.field: read for read in reads}
    identities: list[str] = []
    for name in schema.identity_fields:
        identity = by_name[name]
        raw = identity.reads[0].raw
        if identity.needs_review or not raw or not raw.strip():
            raise ExtractHalt("row_identity_missing", "a row has no verified identity")
        identities.append(raw)
    record = RecordRead(
        schema_name=schema.name,
        schema_version=schema.version,
        record_key=identities[0]
        if len(identities) == 1
        else json.dumps(identities, ensure_ascii=False),
        run_id=run_id,
        read_at=datetime.now(timezone.utc).isoformat(),
        fields=reads,
    )
    record.check_against(schema)
    return record
