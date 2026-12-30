"""The expected-work reconciler: every arrival accounted for, read-only.

All data is synthetic. Each planted case carries its own expected answer, set
where it is planted, so a test never asks the engine what is right.
"""

from __future__ import annotations

import ast
import copy
import json
import math
import os
import pickle
import random
import re
import time
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from openadapt_flow import cli_expected_reconcile, expected_work
from openadapt_flow.__main__ import build_parser
from openadapt_flow.expected_work import (
    Accounting,
    DestinationObservation,
    Disposition,
    ExpectedWorkError,
    ExpectedWorkSpec,
    ReadOnlyHttpReader,
    ScreenReopenReader,
    ScreenView,
    SnapshotDestinationReader,
    WorkerClaim,
    build_report,
    clopper_pearson_upper,
    evaluate_spot_checks,
    finite_population_upper,
    parse_worker_claims,
    reconcile_arrivals,
    render_html,
    select_spot_check_sample,
    stratified_upper,
    with_spot_checks,
)
from openadapt_flow.expected_work.spot_check import _allocate

FIXTURES = Path(__file__).parent / "fixtures" / "expected_work"
NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
D = Disposition


@pytest.fixture(scope="module")
def spec() -> ExpectedWorkSpec:
    return ExpectedWorkSpec.load(FIXTURES / "referral_intake.yaml")


@pytest.fixture(scope="module")
def orders() -> ExpectedWorkSpec:
    return ExpectedWorkSpec.load(FIXTURES / "purchase_orders.yaml")


def arrival(n: int = 1, **changes: Any) -> dict[str, Any]:
    return {
        "referral_id": f"REF-{n:04d}",
        "patient_name": f"Test Person {n}",
        "birth_date": "1980-04-03",
        "procedure_code": f"PX-{n:04d}",
        "estimate": "1250.00",
        "phone_note": "call first",
        "received_at": "2026-03-09T08:00:00Z",
        "due_at": "2026-03-11T17:00:00Z",
        "owner": "front desk",
        **changes,
    }


def record(n: int = 1, **changes: Any) -> dict[str, Any]:
    """The same item as the destination would show it, formatted its own way."""

    return {
        "record_no": f"R{n}",
        "external_ref": f"ref {n:04d}",
        "name": f"TEST  Person {n}",
        "dob": "04/03/1980",
        "procedure": f"PX{n:04d}",
        "estimated_cost": "$1,250.00",
        "note": "call first",
        "entered_at": "2026-03-09T09:30:00Z",
        **changes,
    }


def account(
    spec: ExpectedWorkSpec,
    arrivals: list[dict[str, Any]],
    records: list[dict[str, Any]],
    now: datetime = NOW,
) -> Accounting:
    return reconcile_arrivals(
        spec, arrivals, SnapshotDestinationReader(spec, records), now=now
    )


def only(accounting: Accounting) -> tuple[Disposition, str]:
    (item,) = accounting.items
    return item.disposition, item.reason


class FixedReader:
    def __init__(self, answer: Any) -> None:
        self.answer = answer

    def read(self, obligation_id: str, lookup_keys: Any) -> Any:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def list_record_ids(self) -> list[str]:
        raise NotImplementedError


# -- dispositions ------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "records", "expected"),
    [
        ({}, [record()], (D.NEWLY_CONFIRMED, "all_fields_match")),
        (
            {},
            [record(entered_at="2026-03-01T09:00:00Z")],
            (D.ALREADY_SATISFIED, "already_there"),
        ),
        (
            {},
            [record(entered_at="2026-03-08")],
            (D.ALREADY_SATISFIED, "already_there"),
        ),
        (
            {"intake_status": " Cancelled "},
            [],
            (D.VALIDLY_CLOSED_OR_REPEAT, "closed_at_intake"),
        ),
        ({}, [], (D.OPEN_WITHIN_DEADLINE, "not_there_yet")),
        ({"due_at": NOW.isoformat()}, [], (D.OPEN_WITHIN_DEADLINE, "not_there_yet")),
        (
            {"due_at": "2026-03-10T11:59:59Z"},
            [],
            (D.OVERDUE_UNCONFIRMED, "past_deadline"),
        ),
        # Due on a day means by the end of that day.
        ({"due_at": "2026-03-10"}, [], (D.OPEN_WITHIN_DEADLINE, "not_there_yet")),
        ({"due_at": None}, [], (D.NEEDS_REVIEW, "no_deadline")),
        ({"due_at": "soon"}, [], (D.NEEDS_REVIEW, "no_deadline")),
        ({"referral_id": "--"}, [record()], (D.NEEDS_REVIEW, "no_lookup_key")),
        ({"repeat_of": "REF-9999"}, [], (D.NEEDS_REVIEW, "bad_repeat_link")),
        ({"repeat_of": "REF-0001"}, [], (D.NEEDS_REVIEW, "bad_repeat_link")),
        ({}, [record(dob="05/03/1980")], (D.NEEDS_REVIEW, "fields_differ")),
        ({}, [record(procedure=None)], (D.NEEDS_REVIEW, "fields_differ")),
        ({"estimate": ""}, [record()], (D.NEEDS_REVIEW, "fields_differ")),
        (
            {},
            [record(), record(record_no="R1b")],
            (D.NEEDS_REVIEW, "duplicate_records"),
        ),
        # The same record number twice is still two rows.
        ({}, [record(), record()], (D.NEEDS_REVIEW, "duplicate_records")),
    ],
)
def test_each_disposition(
    spec: ExpectedWorkSpec, change: Any, records: Any, expected: Any
) -> None:
    accounting = account(spec, [arrival(**change)], records)
    assert only(accounting) == expected
    assert sum(accounting.counts_by_disposition.values()) == 1


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (DestinationObservation("ambiguous"), "unclear_record"),
        (DestinationObservation("unreachable"), "unreachable"),
        (TimeoutError("no answer"), "unreachable"),
        (None, "unreachable"),
        ({"status": "found"}, "unreachable"),
        # Found, but no record can be named; and a status nobody listed.
        (DestinationObservation("found"), "unclear_record"),
        (DestinationObservation("fine"), "unclear_record"),  # type: ignore[arg-type]
    ],
)
def test_a_read_that_proves_nothing_needs_review(
    spec: ExpectedWorkSpec, answer: Any, reason: str
) -> None:
    accounting = reconcile_arrivals(spec, [arrival()], FixedReader(answer), now=NOW)
    assert only(accounting) == (D.NEEDS_REVIEW, reason)
    assert accounting.unmatched_destination_records is None
    assert "not looked for" in (accounting.unmatched_note or "")


def test_differing_fields_are_named_and_optional_ones_do_not_block(
    spec: ExpectedWorkSpec,
) -> None:
    bad = record(name="Someone Else", estimated_cost="$1,250.01")
    (item,) = account(spec, [arrival()], [bad]).items
    assert item.differing_fields == ("patient_name", "estimate")
    (item,) = account(spec, [arrival()], [record(note="no call")]).items
    assert item.disposition is D.NEWLY_CONFIRMED
    assert item.notes == ("phone_note differs, but isn't a required field.",)


def test_a_reader_can_say_the_record_was_already_there(spec: ExpectedWorkSpec) -> None:
    look = SnapshotDestinationReader(spec, [record()]).read(
        "x", {"referral_id": "REF-0001"}
    )
    before = DestinationObservation(
        "found", look.fields, ("R1",), already_present_before_arrival=True
    )
    accounting = reconcile_arrivals(spec, [arrival()], FixedReader(before), now=NOW)
    assert only(accounting) == (D.ALREADY_SATISFIED, "already_there")


@pytest.mark.parametrize("made", [None, "2026-03-09", "last week"])
def test_unknown_record_age_is_stated(spec: ExpectedWorkSpec, made: Any) -> None:
    (item,) = account(spec, [arrival()], [record(entered_at=made)]).items
    assert item.disposition is D.NEWLY_CONFIRMED
    assert "there before the item arrived" in item.notes[0]


def test_repeats_follow_their_link_and_circles_are_refused(
    spec: ExpectedWorkSpec,
) -> None:
    rows = [
        arrival(1),
        arrival(2, repeat_of="REF-0001"),
        arrival(3, repeat_of="REF-0002"),
        arrival(4, repeat_of="REF-0005"),
        arrival(5, repeat_of="REF-0004"),
    ]
    # The repeat was entered as well: the work was done twice.
    accounting = account(spec, rows, [record(1), record(2)])
    assert [i.reason for i in accounting.items] == [
        "all_fields_match",
        "repeat",
        "repeat",
        "bad_repeat_link",
        "bad_repeat_link",
    ]
    assert "none was expected" in accounting.items[1].notes[0]
    assert accounting.items[2].notes == ()
    assert accounting.unmatched_destination_records == ()


def test_a_repeated_arrival_id_is_counted_twice_and_reviewed(
    spec: ExpectedWorkSpec,
) -> None:
    rows = [arrival(1), arrival(1), arrival(2, repeat_of="REF-0001")]
    accounting = account(spec, rows, [record(1)])
    assert accounting.received == 3
    assert [i.reason for i in accounting.items] == [
        "repeated_id",
        "repeated_id",
        "bad_repeat_link",
    ]


def test_one_record_never_confirms_two_arrivals(orders: ExpectedWorkSpec) -> None:
    rows, records = [po(1), {**po(1), "ticket": "T-other"}], [po_record(1)]
    accounting = account(orders, rows, records)
    assert [i.reason for i in accounting.items] == ["shared_record"] * 2


def test_unmatched_records_are_listed(spec: ExpectedWorkSpec) -> None:
    records = [record(1), record(7), record(8, external_ref=None, record_no=None)]
    accounting = account(spec, [arrival(1)], records)
    assert accounting.unmatched_destination_records == ("R7", "(no id, row 3)")


def test_the_accounting_refuses_counts_that_do_not_add_up(
    spec: ExpectedWorkSpec,
) -> None:
    accounting = account(spec, [arrival(1), arrival(2)], [record(1)])
    good = accounting.model_dump()
    Accounting.model_validate(good)
    wrong_counts = {**good["counts_by_disposition"], D.NEWLY_CONFIRMED: 2}
    for change in (
        {"counts_by_disposition": wrong_counts},
        {"received": 3},
        {"items": good["items"][:1]},
        {"items": [good["items"][0]] * 2},
    ):
        with pytest.raises(ValidationError):
            Accounting.model_validate({**good, **change})


def test_checked_counts_cannot_be_changed(spec: ExpectedWorkSpec) -> None:
    rows = [arrival(1), arrival(2)]
    reader = SnapshotDestinationReader(spec, [record(1)])
    report = build_report(spec, rows, reader, now=NOW)
    counts: Any = report.counts_by_disposition
    with pytest.raises(TypeError):
        counts[D.NEWLY_CONFIRMED] = 0
    with pytest.raises(TypeError):
        del counts[D.NEWLY_CONFIRMED]
    for name in ("clear", "update", "pop", "setdefault"):
        assert not hasattr(counts, name)
    # Neither a dump nor the dict it was built from reaches the stored counts.
    given = report.accounting.model_dump()
    rebuilt = Accounting.model_validate(given)
    given["counts_by_disposition"].clear()
    assert rebuilt == report.accounting
    assert sum(rebuilt.counts_by_disposition.values()) == rebuilt.received == 2
    assert dict(counts) == counts == {d: counts[d] for d in D}
    assert Accounting.model_validate_json(rebuilt.model_dump_json()) == rebuilt
    assert copy.deepcopy(rebuilt) == pickle.loads(pickle.dumps(rebuilt)) == rebuilt
    assert report.content_sha256() == report.report_sha256


# -- which record is which ---------------------------------------------------


def test_two_rows_with_one_record_id_confirm_nobody(spec: ExpectedWorkSpec) -> None:
    rows = [arrival(1), arrival(2)]
    records = [record(1, record_no="R1"), record(2, record_no=" R1 ")]
    report = build_report(spec, rows, SnapshotDestinationReader(spec, records), now=NOW)
    items = report.accounting.items
    assert [(i.disposition, i.reason) for i in items] == [
        (D.NEEDS_REVIEW, "repeated_record_id")
    ] * 2
    assert [i.matched_record_ids for i in items] == [("R1 (row 1)",), ("R1 (row 2)",)]
    assert [i.original_record_ids for i in items] == [("R1",), ("R1",)]
    assert report.needs_attention


@pytest.mark.parametrize("entered", ["2026-03-09T09:30:00Z", "2026-03-01"])
def test_a_twin_id_on_a_row_nobody_asked_for_blocks_too(
    spec: ExpectedWorkSpec, entered: str
) -> None:
    records = [record(1, entered_at=entered), record(9, record_no="R1")]
    accounting = account(spec, [arrival(1)], records)
    assert only(accounting) == (D.NEEDS_REVIEW, "repeated_record_id")


@pytest.mark.parametrize("blank", [None, "", "  ", {"id": 1}])
def test_a_record_without_an_id_confirms_nothing(
    spec: ExpectedWorkSpec, blank: Any
) -> None:
    accounting = account(spec, [arrival(1)], [record(1, record_no=blank)])
    assert only(accounting) == (D.NEEDS_REVIEW, "no_record_id")
    assert accounting.items[0].matched_record_ids == ("(no id, row 1)",)
    assert accounting.items[0].original_record_ids == (None,)


def test_other_readers_need_a_distinct_record_id_too(spec: ExpectedWorkSpec) -> None:
    def judge(reader: Any, *rows: Any) -> list[str]:
        done = reconcile_arrivals(spec, rows or [arrival()], reader, now=NOW)
        return [i.reason for i in done.items]

    blank, _ = screen(spec, SCREEN, record_ids=(" ",))
    assert judge(blank) == ["no_record_id"]
    unnamed, _ = http_reader(spec, [record(1, record_no=None)])
    assert judge(unnamed) == ["no_record_id"]
    two = {"n": 2, "r": [record(1), record(2, record_no="R1")]}
    twins, _ = http_reader(spec, two, records_path="r", total_path="n")
    assert judge(twins) == ["repeated_record_id"]

    # A list that names the id twice, though each look shows one record.
    def reopen(obligation_id: str, keys: Any) -> ScreenView:
        return ScreenView("found", ("R1",), text=SCREEN)

    listed = ScreenReopenReader(
        spec, reopen, labels=LABELS, list_ids=lambda: ["R1", "R1"]
    )
    assert judge(listed) == ["repeated_record_id"]

    # One look at a time, each with the same id: only the engine can see it.
    class OneAtATime(FixedReader):
        def read(self, obligation_id: str, lookup_keys: Any) -> Any:
            n = int(obligation_id[-1])
            return SnapshotDestinationReader(spec, [record(n, record_no="R1")]).read(
                obligation_id, lookup_keys
            )

    assert judge(OneAtATime(None), arrival(1), arrival(2)) == ["shared_record"] * 2


@pytest.mark.parametrize(
    ("shown", "listed", "reason", "unmatched", "uncertain"),
    [
        ("R1", ["R1", " R1 "], "repeated_record_id", (), ("R1", " R1 ")),
        (" R1 ", ["R1", "R1"], "repeated_record_id", (), ("R1", "R1")),
        ("R1", ["R2"], "record_not_listed", ("R2",), ()),
        ("R1", [], "record_not_listed", (), ()),
        (" R1 ", ["R1", "R2"], "all_fields_match", ("R2",), ()),
        ("R1", [" R1 "], "all_fields_match", (), ()),
    ],
)
def test_a_full_list_must_show_the_record_exactly_once(
    spec: ExpectedWorkSpec,
    shown: str,
    listed: list[str],
    reason: str,
    unmatched: Any,
    uncertain: Any,
) -> None:
    def reopen(obligation_id: str, keys: Any) -> ScreenView:
        return ScreenView("found", (shown,), text=SCREEN)

    reader = ScreenReopenReader(spec, reopen, labels=LABELS, list_ids=lambda: listed)
    report = build_report(spec, [arrival()], reader, now=NOW)
    sure = reason == "all_fields_match"
    place = D.NEWLY_CONFIRMED if sure else D.NEEDS_REVIEW
    assert only(report.accounting) == (place, reason)
    assert report.needs_attention is not sure
    assert ("show it exactly once" in render_html(report)) is (
        reason == "record_not_listed"
    )
    assert report.accounting.unmatched_destination_records == unmatched
    assert report.accounting.uncertain_destination_records == uncertain


def test_a_third_record_that_may_match_is_not_called_unmatched() -> None:
    spec = ExpectedWorkSpec.model_validate(
        {
            "schema_version": "openadapt.expected-work/v1",
            "title": "t",
            "id_field": "id",
            "match_keys": [{"name": "day", "kind": "date"}],
            "fields": [{"name": "x"}],
            "destination": {"record_id_field": "rid"},
            "deadline_field": "due",
        }
    )
    rows = [{"id": "1", "day": "2026-04-03", "x": "a", "due": "2026-04-01"}]
    days = ("2026-04-03", "2026-04-03", "03/04/2026", "2026-05-05")
    records = [{"rid": f"R{n}", "day": d, "x": "a"} for n, d in enumerate(days, 1)]
    accounting = account(spec, rows, records)
    assert only(accounting) == (D.NEEDS_REVIEW, "duplicate_records")
    assert accounting.uncertain_destination_records == ("R1", "R2", "R3")
    assert accounting.unmatched_destination_records == ("R4",)


def test_records_with_no_certain_arrival_are_kept_apart(
    spec: ExpectedWorkSpec,
) -> None:
    raw = spec.model_dump()
    raw["match_keys"] = [
        {"name": "birth_date", "kind": "date", "destination_field": "dob"}
    ]
    vague = ExpectedWorkSpec.model_validate(raw)
    reader = SnapshotDestinationReader(vague, [record(1)])
    report = build_report(vague, [arrival(1)], reader, now=NOW)
    assert only(report.accounting) == (D.NEEDS_REVIEW, "unclear_record")
    assert report.accounting.unmatched_destination_records == ()
    assert report.accounting.uncertain_destination_records == ("R1",)
    page = render_html(report)
    assert "Every record listed belongs to an arrival" not in page
    assert "Records with no certain arrival: 1" in page

    # Certain, doubtful and unmatched records, each in one place.
    records = [record(1), record(2), record(2, record_no="R2b"), record(9)]
    records += [record(3, name="Someone Else"), record(4, record_no=None)]
    accounting = account(spec, [arrival(n) for n in (1, 2, 3, 4)], records)
    assert accounting.unmatched_destination_records == ("R9",)
    assert accounting.uncertain_destination_records == ("R2", "R2b", "(no id, row 6)")

    sure = build_report(
        spec, [arrival(1)], SnapshotDestinationReader(spec, [record(1)]), now=NOW
    )
    assert sure.accounting.uncertain_destination_records == ()
    assert "Every record listed belongs to an arrival" in render_html(sure)


@pytest.mark.parametrize(
    ("made", "seen", "received", "conflict"),
    [
        ("2026-03-12T09:00:00Z", "2026-03-10T11:00:00Z", None, True),
        ("2026-03-12T09:00:00Z", None, None, True),  # after the judging time
        ("2026-03-11", None, None, True),
        ("2026-03-10T11:30:00Z", "2026-03-10T11:00:00Z", None, True),
        ("2026-03-10", "2026-03-09", None, True),
        ("2026-03-09T09:30:00Z", None, "2026-03-11T08:00:00Z", True),
        # A whole day conflicts only when all of it does.
        ("2026-03-10", "2026-03-10T11:00:00Z", None, False),
        ("2026-03-10T11:00:00Z", "2026-03-10", None, False),
        ("2026-03-10T11:00:00Z", "2026-03-10T11:00:00Z", None, False),
        ("2026-03-10T11:00:00Z", "this morning", None, False),
    ],
)
def test_times_that_cannot_both_be_true_need_review(
    spec: ExpectedWorkSpec, made: Any, seen: Any, received: Any, conflict: bool
) -> None:
    row = arrival(**({"received_at": received} if received else {}))
    reader = SnapshotDestinationReader(
        spec, [record(entered_at=made)], observed_at=seen
    )
    accounting = reconcile_arrivals(spec, [row], reader, now=NOW)
    assert only(accounting) == (
        (D.NEEDS_REVIEW, "times_conflict")
        if conflict
        else (D.NEWLY_CONFIRMED, "all_fields_match")
    )


def test_a_reader_cannot_call_a_later_record_older(spec: ExpectedWorkSpec) -> None:
    look = DestinationObservation(
        "found",
        SnapshotDestinationReader(spec, [record()])
        .read("x", {"referral_id": "REF-0001"})
        .fields,
        ("R1",),
        already_present_before_arrival=True,
        record_created_at="2026-03-09T09:30:00Z",
    )
    accounting = reconcile_arrivals(spec, [arrival()], FixedReader(look), now=NOW)
    assert only(accounting) == (D.NEEDS_REVIEW, "times_conflict")


@pytest.mark.parametrize(
    ("made", "expected"),
    [
        ("2026-03-09T09:30:00Z", (D.ALREADY_SATISFIED, "already_there")),
        ("2026-03-09T23:59:59Z", (D.ALREADY_SATISFIED, "already_there")),
        ("2026-03-09", (D.ALREADY_SATISFIED, "already_there")),
        ("2026-03-10T00:00:00Z", (D.NEEDS_REVIEW, "times_conflict")),
    ],
)
def test_an_arrival_dated_by_day_covers_the_whole_day(
    spec: ExpectedWorkSpec, made: str, expected: Any
) -> None:
    look = DestinationObservation(
        "found",
        SnapshotDestinationReader(spec, [record()])
        .read("x", {"referral_id": "REF-0001"})
        .fields,
        ("R1",),
        already_present_before_arrival=True,
        record_created_at=made,
    )
    row = arrival(received_at="2026-03-09")
    accounting = reconcile_arrivals(spec, [row], FixedReader(look), now=NOW)
    assert only(accounting) == expected


def test_a_record_made_on_the_day_of_arrival_has_an_unknown_age(
    spec: ExpectedWorkSpec,
) -> None:
    row = arrival(received_at="2026-03-09")
    (item,) = account(spec, [row], [record()]).items
    assert item.disposition is D.NEWLY_CONFIRMED
    assert "there before the item arrived" in item.notes[0]
    (item,) = account(spec, [row], [record(entered_at="2026-03-10")]).items
    assert item.disposition is D.NEWLY_CONFIRMED and item.notes == ()


@pytest.mark.parametrize(
    ("received", "due", "expected"),
    [
        ("2026-03-10T12:00:01Z", "2026-03-12", (D.NEEDS_REVIEW, "times_conflict")),
        ("2026-03-11", "2026-03-12", (D.NEEDS_REVIEW, "times_conflict")),
        ("2026-03-11", "2026-03-09", (D.NEEDS_REVIEW, "times_conflict")),
        # Today, or this very moment, isn't the future.
        ("2026-03-10", "2026-03-12", (D.OPEN_WITHIN_DEADLINE, "not_there_yet")),
        (NOW.isoformat(), "2026-03-12", (D.OPEN_WITHIN_DEADLINE, "not_there_yet")),
    ],
)
def test_an_arrival_from_the_future_with_no_record_needs_review(
    spec: ExpectedWorkSpec, received: str, due: str, expected: Any
) -> None:
    row = arrival(received_at=received, due_at=due)
    report = build_report(spec, [row], SnapshotDestinationReader(spec, []), now=NOW)
    assert only(report.accounting) == expected
    assert report.needs_attention is (expected[0] is D.NEEDS_REVIEW)


def test_the_new_explanations_read_plainly(spec: ExpectedWorkSpec) -> None:
    records = [
        record(1, record_no=None),
        record(2, record_no="same"),
        record(3, record_no="same"),
        record(4, entered_at="2026-03-12"),
    ]
    page = render_html(
        build_report(
            spec,
            [arrival(n) for n in (1, 2, 3, 4)],
            SnapshotDestinationReader(spec, records),
            now=NOW,
        )
    )
    for text in ("no record id", "times contradict each other", "record&#x27;s id"):
        assert text in page
    jargon = r"\b(identity|raw|label|disposition|obligation|snapshot|stratum)\b"
    assert not re.search(jargon, page, re.IGNORECASE)


# -- the snapshot reader -----------------------------------------------------


def test_a_cut_off_export_never_says_not_found(
    spec: ExpectedWorkSpec, tmp_path: Path
) -> None:
    path = tmp_path / "export.json"
    path.write_text(json.dumps({"records": [record(1)], "complete": False}))
    reader = SnapshotDestinationReader.load(spec, path)
    accounting = reconcile_arrivals(spec, [arrival(1), arrival(2)], reader, now=NOW)
    assert {i.reason for i in accounting.items} == {"unreachable"}
    assert accounting.unmatched_destination_records is None


def test_codes_split_in_different_places_are_different(spec: ExpectedWorkSpec) -> None:
    row = arrival(referral_id="12-345")
    accounting = account(spec, [row], [record(external_ref="123-45")])
    assert only(accounting) == (D.OPEN_WITHIN_DEADLINE, "not_there_yet")
    assert accounting.unmatched_destination_records == ("R1",)


def test_a_key_date_that_reads_two_ways_is_not_an_absence() -> None:
    raw = {
        "schema_version": "openadapt.expected-work/v1",
        "title": "t",
        "id_field": "id",
        "match_keys": [{"name": "day", "kind": "date"}],
        "fields": [{"name": "x"}],
        "destination": {"record_id_field": "rid"},
        "deadline_field": "due",
    }
    spec = ExpectedWorkSpec.model_validate(raw)
    rows = [{"id": "1", "day": "2026-04-03", "x": "a", "due": "2026-01-01"}]
    records = [{"rid": "R", "day": "03/04/2026", "x": "a"}]
    assert only(account(spec, rows, records)) == (D.NEEDS_REVIEW, "unclear_record")


# -- the screen reader -------------------------------------------------------

SCREEN = """Referral 1
external_ref: REF-0001
Name: Test Person 1
dob: 04/03/1980
procedure: PX-0001
Estimated cost: $1,250.00
note: call first"""
LABELS = {"name": "Name", "estimated_cost": "Estimated cost"}


def screen(spec: ExpectedWorkSpec, text: str, **view: Any) -> Any:
    asked: list[Any] = []

    def reopen(obligation_id: str, keys: Any) -> ScreenView:
        asked.append((obligation_id, dict(keys)))
        return ScreenView(
            **{"status": "found", "record_ids": ("R1",), "text": text, **view}
        )

    return ScreenReopenReader(spec, reopen, labels=LABELS), asked


def test_the_reopened_screen_confirms_a_matching_record(spec: ExpectedWorkSpec) -> None:
    reader, asked = screen(spec, SCREEN, screenshot=b"png")
    accounting = reconcile_arrivals(spec, [arrival()], reader, now=NOW)
    assert only(accounting) == (D.NEWLY_CONFIRMED, "all_fields_match")
    # It is told which record to open, never what the record should say.
    assert asked == [("REF-0001", {"referral_id": "REF-0001"})]
    look = accounting.items[0]
    assert look.evidence_sha256 is not None and len(look.evidence_sha256) == 64
    assert accounting.unmatched_destination_records is None


@pytest.mark.parametrize(
    ("before", "after", "reason"),
    [
        ("REF-0001", "REF-0002", "unclear_record"),  # another record is open
        ("external_ref: REF-0001\n", "", "unclear_record"),  # no key on screen
        ("PX-0001", "PX-O001", "fields_differ"),  # a look-alike character
        ("procedure: PX-0001\n", "", "fields_differ"),
        ("$1,250.00", "$1,205.00", "fields_differ"),
        ("note:", "Name: Other Person\nnote:", "fields_differ"),  # shown twice
    ],
)
def test_the_reopened_screen_is_read_carefully(
    spec: ExpectedWorkSpec, before: str, after: str, reason: str
) -> None:
    assert before in SCREEN
    reader, _ = screen(spec, SCREEN.replace(before, after))
    accounting = reconcile_arrivals(spec, [arrival()], reader, now=NOW)
    assert only(accounting) == (D.NEEDS_REVIEW, reason)


def test_a_screen_that_fails_to_open_needs_review(spec: ExpectedWorkSpec) -> None:
    def reopen(obligation_id: str, keys: Any) -> ScreenView:
        raise RuntimeError("window closed")

    reader = ScreenReopenReader(spec, reopen)
    accounting = reconcile_arrivals(spec, [arrival()], reader, now=NOW)
    assert only(accounting) == (D.NEEDS_REVIEW, "unreachable")


# -- the HTTP reader ---------------------------------------------------------


def http_reader(
    spec: ExpectedWorkSpec, body: Any = None, status: int = 200, **options: Any
) -> tuple[ReadOnlyHttpReader, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    reply = options.pop("reply_headers", {})

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json=body, headers=reply)

    return (
        ReadOnlyHttpReader(
            spec,
            options.pop("url", "https://records.example.test/search?view=all"),
            params={"referral_id": "ref"},
            allowed_hosts=options.pop("allowed_hosts", ["records.example.test"]),
            client=httpx.Client(transport=httpx.MockTransport(handler)),
            **options,
        ),
        sent,
    )


@pytest.mark.parametrize(
    "method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "get", "GET ", "", None]
)
def test_http_refuses_every_other_method_before_sending(
    spec: ExpectedWorkSpec, method: Any
) -> None:
    reader, sent = http_reader(spec, [])
    with pytest.raises(PermissionError):
        reader.request(method, "https://records.example.test/search")
    assert sent == []


@pytest.mark.parametrize(
    "url",
    [
        "http://records.example.test/",
        "https://other.example.test/",
        "https://records.example.test.evil.test/",
        "https://records.example.test:8443/",
        "https://records.example.test@evil.test/",
        "https://user@records.example.test/",
        "https://evil.test\\@records.example.test/",
        "https://records.example.test/a b",
        "https://records.example.test:port/",
        "https://records.example.test/x?_method=DELETE",
        "file:///etc/hosts",
        "//records.example.test/",
        "",
    ],
)
def test_http_refuses_urls_off_the_list(spec: ExpectedWorkSpec, url: str) -> None:
    reader, sent = http_reader(spec, [])
    with pytest.raises(PermissionError):
        reader.request("GET", url)
    with pytest.raises(PermissionError):
        http_reader(spec, [], url=url)
    assert sent == []


def test_http_refuses_a_method_override_header(spec: ExpectedWorkSpec) -> None:
    with pytest.raises(PermissionError):
        http_reader(spec, [], headers={"X-HTTP-Method-Override": "DELETE"})


def test_http_reads_one_record_with_get(spec: ExpectedWorkSpec) -> None:
    reader, sent = http_reader(
        spec, {"data": {"rows": [record()]}}, records_path="data.rows"
    )
    accounting = reconcile_arrivals(spec, [arrival()], reader, now=NOW)
    assert only(accounting) == (D.NEWLY_CONFIRMED, "all_fields_match")
    assert [r.method for r in sent] == ["GET"]
    assert dict(sent[0].url.params) == {"view": "all", "ref": "REF-0001"}
    assert reader.request("HEAD", "https://records.example.test/").status_code == 200


@pytest.mark.parametrize(
    ("body", "options", "status"),
    [
        ([], {}, "not_found"),
        ([record(1), record(1, record_no="R1b")], {}, "duplicate"),
        # The server ignored the search, so this may be one page of many.
        ([record(2)], {}, "ambiguous"),
        ([record(1), record(2)], {}, "ambiguous"),
        ({"n": 2, "r": [record(1), record(2)]}, {"total_path": "n"}, "found"),
        ({"n": 3, "r": [record(1), record(2)]}, {"total_path": "n"}, "unreachable"),
        ({"r": None}, {"records_path": "r"}, "unreachable"),
        ([], {"status": 404}, "unreachable"),
        ([], {"status": 302, "reply_headers": {"location": "/x"}}, "unreachable"),
        (
            [record(1)],
            {"reply_headers": {"link": '</search?page=2>; rel="next"'}},
            "unreachable",
        ),
    ],
)
def test_http_answers(
    spec: ExpectedWorkSpec, body: Any, options: Any, status: str
) -> None:
    options = dict(options)
    if "total_path" in options:
        options["records_path"] = "r"
    reader, sent = http_reader(spec, body, **options)
    assert reader.read("x", {"referral_id": "REF-0001"}).status == status
    assert len(sent) == 1  # a redirect or next page is never followed


# -- nothing in the package can write ----------------------------------------


def test_the_package_has_no_way_to_write() -> None:
    root = Path(expected_work.__file__).parent
    allowed = {
        "openadapt_flow.expected_work",
        "openadapt_flow.runtime.effects.readback_values",
        "openadapt_flow.verdict",
        "openadapt_flow.verdict_sites",
        # Standard library and the read client.
        *("__future__ collections collections.abc contextlib dataclasses").split(),
        *("datetime enum hashlib html httpx json math pathlib pydantic").split(),
        *("fractions random re typing urllib.parse yaml zoneinfo").split(),
    }
    writes = {"write_text", "write_bytes", "open", "unlink", "post", "put", "patch"}
    writes |= {"delete", "click", "type_text", "press", "mkdir", "rename", "stream"}
    for path in sorted(root.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                base = ".".join(name.split(".")[:2])
                assert name in allowed or base in allowed, (path.name, name)
            if isinstance(node, ast.Call):
                called = getattr(node.func, "attr", getattr(node.func, "id", ""))
                assert called not in writes, (path.name, called)


# -- workers' claims ---------------------------------------------------------


def test_claims_are_judged_after_and_change_nothing(spec: ExpectedWorkSpec) -> None:
    rows = [
        arrival(1),
        arrival(2),
        arrival(3, due_at="2026-03-09T10:00:00Z"),
        arrival(4),
        arrival(5, intake_status="closed"),
    ]
    records = [record(1), record(4, name="Wrong Person")]
    claims = parse_worker_claims(
        [
            {"obligation_id": f"REF-{n:04d}", "claimed_status": s, "worker_kind": "bot"}
            for n, s in [
                (1, "done"),
                (2, "Success"),
                (3, " COMPLETED "),
                (4, "done"),
                (5, "done"),
                (3, "failed"),
                (99, "done"),
            ]
        ]
    )
    reader = SnapshotDestinationReader(spec, records)
    plain = build_report(spec, rows, reader, now=NOW)
    told = build_report(spec, rows, reader, now=NOW, worker_claims=claims)
    assert plain.accounting.model_dump_json() == told.accounting.model_dump_json()
    assert plain.spot_check == told.spot_check
    overlay = told.worker_overlay
    assert overlay is not None
    flags = [(c.claim.obligation_id, c.false_completion_claim) for c in overlay.claims]
    assert flags == [
        ("REF-0001", False),
        ("REF-0002", True),
        ("REF-0003", True),
        ("REF-0004", True),
        ("REF-0005", False),
        ("REF-0003", False),
    ]
    assert overlay.false_completion_items == 3
    assert [c.obligation_id for c in overlay.claims_without_arrival] == ["REF-0099"]


# -- spot checks -------------------------------------------------------------


def test_clopper_pearson_values() -> None:
    assert clopper_pearson_upper(22, 0) == pytest.approx(0.1273, abs=5e-5)
    assert clopper_pearson_upper(300, 0) == pytest.approx(0.00994, abs=1e-5)
    assert clopper_pearson_upper(1, 0) == pytest.approx(0.95)
    assert clopper_pearson_upper(5, 5) == 1.0
    # One miss in two has a closed form: 1 - p^2 = 0.05.
    assert clopper_pearson_upper(2, 1) == pytest.approx(0.95**0.5, abs=1e-12)
    # A limit can be below the rate seen when alpha is large.
    assert clopper_pearson_upper(2, 1, alpha=0.9) == pytest.approx(
        math.sqrt(0.1), abs=1e-9
    )
    for bad in ((0, 0), (5, 6), (5, -1)):
        with pytest.raises(ValueError):
            clopper_pearson_upper(*bad)


@pytest.mark.parametrize(("n", "k"), [(10, 1), (22, 3), (300, 7), (40, 39)])
def test_the_bound_solves_the_exact_binomial(n: int, k: int) -> None:
    from math import comb

    p = clopper_pearson_upper(n, k)
    tail = sum(comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(k + 1))
    assert tail == pytest.approx(0.05, rel=1e-9)
    assert p > clopper_pearson_upper(n, k - 1)


def test_the_finite_limit_holds_for_every_possible_truth() -> None:
    """Drawn without replacement, the limit is at or above the true rate at
    least 95% of the time, whatever the truth is."""

    def coverage(limits: list[float], size: int, n: int, bad: int) -> float:
        return sum(
            math.comb(bad, k) * math.comb(size - bad, n - k) / math.comb(size, n)
            for k, limit in enumerate(limits)
            if limit >= bad / size
        )

    for size, n in ((79, 4), (79, 22), (30, 22), (12, 5), (7, 7), (1, 1)):
        exact = [finite_population_upper(size, n, k) for k in range(n + 1)]
        for bad in range(size + 1):
            assert coverage(exact, size, n, bad) >= 0.95 - 1e-12
    # With 78 of 79 wrong, the binomial limit falls just short of the truth.
    # The exact one is 78: one item was seen to be right, so 79 can't be.
    assert clopper_pearson_upper(4, 3) < 78 / 79
    assert finite_population_upper(79, 4, 3) == 78 / 79
    binomial = [clopper_pearson_upper(4, k) for k in range(5)]
    assert coverage(binomial, 79, 4, 78) < 0.95


def test_the_finite_limit_at_its_edges() -> None:
    assert finite_population_upper(79, 4, 4) == 1.0
    # Everything was checked, so nothing is left to estimate.
    assert [finite_population_upper(7, 7, k) for k in range(8)] == [
        k / 7 for k in range(8)
    ]
    assert finite_population_upper(300, 22, 0) == 0.12  # as in the docs
    # A very large group comes close to the binomial limit.
    assert finite_population_upper(10**6, 22, 3) == pytest.approx(
        clopper_pearson_upper(22, 3), abs=1e-4
    )
    for bad in ((3, 4, 0), (5, 0, 0), (5, 2, 3), (5, 2, -1), (5, 2, 1, 0.0)):
        with pytest.raises(ValueError):
            finite_population_upper(*bad)


def confirmed_report(spec: ExpectedWorkSpec, new: int, old: int, size: int) -> Any:
    rows = [arrival(n) for n in range(1, new + old + 3)]
    records = [record(n) for n in range(1, new + 1)] + [
        record(n, entered_at="2026-01-01") for n in range(new + 1, new + old + 1)
    ]
    reader = SnapshotDestinationReader(spec, records)
    return build_report(spec, rows, reader, now=NOW, sample_size=size, seed=5)


def test_the_sample_holds_both_confirmed_groups(spec: ExpectedWorkSpec) -> None:
    report = confirmed_report(spec, 60, 2, 22)
    check = report.spot_check
    assert check == select_spot_check_sample(report, 22, 5)
    assert check.sample_ids != select_spot_check_sample(report, 22, 6).sample_ids
    assert [(s.population, s.sampled) for s in check.strata] == [(60, 21), (2, 1)]
    place = {i.obligation_id: i.disposition for i in report.accounting.items}
    assert {place[i] for i in check.sample_ids} == {
        D.NEWLY_CONFIRMED,
        D.ALREADY_SATISFIED,
    }
    assert len(select_spot_check_sample(report, 500, 5).sample_ids) == 62
    assert select_spot_check_sample(report, 0, 5).sample_ids == ()
    with pytest.raises(ValueError):
        select_spot_check_sample(report, -1, 5)


def test_the_allocation_always_adds_up() -> None:
    a, b = D.NEWLY_CONFIRMED, D.ALREADY_SATISFIED
    for new in range(0, 12):
        for old in range(0, 12):
            for wanted in range(0, 26):
                got = _allocate({a: new, b: old}, wanted)
                assert sum(got.values()) == min(wanted, new + old)
                assert 0 <= got[a] <= new and 0 <= got[b] <= old
                if wanted >= 2 and new and old:
                    assert got[a] and got[b]


def test_nothing_checked_is_unmeasured(spec: ExpectedWorkSpec) -> None:
    report = confirmed_report(spec, 30, 5, 22)
    for verdicts in ({}, {report.spot_check.sample_ids[0]: "could_not_check"}):
        check = evaluate_spot_checks(report, verdicts)  # type: ignore[arg-type]
        assert check.spot_check_status == "unmeasured"
        assert check.upper_error_bound_95 is None
        assert check.measured_miss_rate is None
    assert "Unmeasured." in render_html(report)


def test_a_persons_answers_give_a_rate_and_a_bound(spec: ExpectedWorkSpec) -> None:
    report = confirmed_report(spec, 30, 5, 22)
    ids = report.spot_check.sample_ids
    clean = evaluate_spot_checks(report, {i: "correct" for i in ids})
    assert (clean.spot_check_status, clean.checked, clean.misses) == ("measured", 22, 0)
    assert [(s.population, s.checked) for s in clean.strata] == [(30, 19), (5, 3)]
    # Each group's limit at 2.5%, weighted by its size.
    expected = (
        30 * finite_population_upper(30, 19, 0, 0.025)
        + 5 * finite_population_upper(5, 3, 0, 0.025)
    ) / 35
    assert clean.upper_error_bound_95 == pytest.approx(expected, abs=1e-9)
    answers: Any = {i: "correct" for i in ids[1:]}
    partly = evaluate_spot_checks(report, answers)
    assert partly.spot_check_status == "incomplete"
    assert partly.unresolved_ids == ids[:1]
    answers[ids[0]] = "wrong"
    done = with_spot_checks(report, answers)
    assert done.spot_check.missed_ids == ids[:1]
    assert done.spot_check.measured_miss_rate == pytest.approx(1 / 22)
    assert (done.spot_check.upper_error_bound_95 or 0) > expected
    assert done.report_sha256 == done.content_sha256() != report.report_sha256
    page = render_html(done)
    assert "found 1 wrong one (4.55% of those checked)" in page
    assert "With 95% confidence, at most" in page
    outside = next(
        i.obligation_id for i in report.accounting.items if i.obligation_id not in ids
    )
    with pytest.raises(ValueError, match="not in the sample"):
        evaluate_spot_checks(report, {outside: "correct"})
    with pytest.raises(ValueError, match="answer correct"):
        evaluate_spot_checks(report, {ids[0]: True})  # type: ignore[dict-item]


def test_an_incomplete_audit_claims_nothing_about_all_items(
    spec: ExpectedWorkSpec,
) -> None:
    report = confirmed_report(spec, 11, 11, 22)
    place = {i.obligation_id: i.disposition for i in report.accounting.items}
    new = [i for i in report.spot_check.sample_ids if place[i] is D.NEWLY_CONFIRMED]
    old = [i for i in report.spot_check.sample_ids if i not in new]
    assert (len(new), len(old)) == (11, 11)
    # One group whole, the other untouched; then the other partly answered.
    for more in ({}, {old[0]: "wrong", old[1]: "could_not_check"}):
        answers: Any = {**{i: "correct" for i in new}, **more}
        done = with_spot_checks(report, answers)
        check = done.spot_check
        assert check.spot_check_status == "incomplete"
        assert check.upper_error_bound_95 is None
        assert (check.checked, check.misses) == ((12, 1) if more else (11, 0))
        whole, part = check.strata
        assert whole.upper_error_bound_95 == 0.0  # all 11 were checked
        assert part.upper_error_bound_95 is None
        page = render_html(done)
        assert "95% confidence" not in page
        assert "gives no limit for all confirmed items" in page
        assert f"checked {check.checked} of the 22 confirmed items" in page


def test_a_group_left_out_of_the_sample_leaves_no_combined_limit(
    spec: ExpectedWorkSpec,
) -> None:
    report = confirmed_report(spec, 4, 4, 1)
    (only_id,) = report.spot_check.sample_ids
    done = with_spot_checks(report, {only_id: "correct"})
    assert done.spot_check.upper_error_bound_95 is None
    assert "95% confidence" not in render_html(done)


def test_the_combined_limit_holds_for_uneven_sampling() -> None:
    """Every possible truth for two groups sampled at very different rates:
    the limit must be at or above the true rate at least 95% of the time."""

    sizes, taken = (40, 10), (2, 8)

    def chance(size: int, bad: int, n: int, k: int) -> float:
        return math.comb(bad, k) * math.comb(size - bad, n - k) / math.comb(size, n)

    def coverage(limits: Any, bad: tuple[int, int]) -> float:
        rate = sum(bad) / sum(sizes)
        return sum(
            chance(sizes[0], bad[0], taken[0], a)
            * chance(sizes[1], bad[1], taken[1], b)
            for (a, b), limit in limits.items()
            if limit >= rate - 1e-12
        )

    seen = [(a, b) for a in range(taken[0] + 1) for b in range(taken[1] + 1)]
    groups = {
        s: [(size, n, k) for size, n, k in zip(sizes, taken, s, strict=True)]
        for s in seen
    }
    combined = {s: stratified_upper(groups[s]) for s in seen}
    pooled = {s: clopper_pearson_upper(sum(taken), sum(s)) for s in seen}
    truths = [(a, b) for a in range(sizes[0] + 1) for b in range(sizes[1] + 1)]
    assert min(coverage(combined, t) for t in truths) >= 0.95
    # Pooling the counts, as if this were one sample, does not hold.
    assert min(coverage(pooled, t) for t in truths) < 0.80


def test_one_group_keeps_its_own_limit() -> None:
    alone = finite_population_upper(30, 22, 1)
    assert stratified_upper([(30, 22, 1), (0, 0, 0)]) == alone
    assert stratified_upper([]) is None
    assert stratified_upper([(5, 5, 0), (1, 0, 0)]) is None


def test_an_item_a_person_found_wrong_needs_attention(spec: ExpectedWorkSpec) -> None:
    report = build_report(
        spec, [arrival()], SnapshotDestinationReader(spec, [record()]), now=NOW
    )
    assert not report.needs_attention
    assert "No item needs a supervisor" in render_html(report)
    assert not with_spot_checks(report, {"REF-0001": "correct"}).needs_attention
    done = with_spot_checks(report, {"REF-0001": "wrong"})
    assert done.needs_attention
    page = render_html(done)
    assert "No item needs a supervisor" not in page
    assert "A person checked this record and found it wrong." in page
    assert "Found wrong by a person: 1" in page
    # The accounting itself is untouched.
    assert only(done.accounting) == (D.NEWLY_CONFIRMED, "all_fields_match")
    assert done.accounting.model_dump_json() == report.accounting.model_dump_json()


def test_a_later_answer_never_drops_an_earlier_one(spec: ExpectedWorkSpec) -> None:
    report = confirmed_report(spec, 3, 0, 3)
    a, b, c = report.spot_check.sample_ids
    first = with_spot_checks(report, {a: "wrong"})
    second = with_spot_checks(first, {b: "correct"})
    assert second.spot_check.missed_ids == (a,)
    assert (second.spot_check.checked, second.spot_check.misses) == (2, 1)
    assert second.needs_attention
    assert with_spot_checks(second, {}) == second
    assert with_spot_checks(second, {a: "wrong"}) == second
    # In parts or all at once, the result is the same.
    everything: Any = {a: "wrong", b: "correct", c: "correct"}
    assert with_spot_checks(second, {c: "correct"}) == with_spot_checks(
        report, everything
    )
    # A recorded answer changes only when asked to.
    for other in ("correct", "could_not_check"):
        change: Any = {a: other}
        with pytest.raises(ValueError, match="already answered differently"):
            with_spot_checks(second, change)
    fixed = with_spot_checks(second, {a: "correct"}, replace=True)
    assert (fixed.spot_check.checked, fixed.spot_check.misses) == (1, 0)
    assert fixed.spot_check.unresolved_ids == (b, c)


# -- the HTML report ---------------------------------------------------------


def test_every_untrusted_value_is_escaped(spec: ExpectedWorkSpec) -> None:
    evil = "\"'><script>alert(1)</script><img src=x onerror=alert(1)>"
    rows = [
        arrival(1, patient_name=evil, owner=evil),
        arrival(2, referral_id=evil),
        arrival(3, referral_id=f"3{evil}", repeat_of=evil + "?"),
    ]
    records = [
        record(1, name=f"other {evil}", record_no=evil),
        record(9, record_no=f"rogue {evil}"),
    ]
    claims = [
        WorkerClaim(
            obligation_id=i, worker_kind=evil, claimed_status="done", claimed_at=evil
        )
        for i in (evil, "REF-0001", f"nobody {evil}")
    ]
    evil_spec = spec.model_copy(update={"title": evil})
    reader = SnapshotDestinationReader(evil_spec, records, observed_at=evil)
    report = build_report(evil_spec, rows, reader, now=NOW, worker_claims=claims)
    page = render_html(report)
    assert "&lt;script&gt;" in page
    assert "<script" not in page and "<img" not in page
    tags = set(re.findall(r"<([a-zA-Z0-9]+)", page))
    assert tags <= {
        *"html head meta title style body h1 h2 p div b span table thead".split(),
        *"tbody tr th td strong ul li code details summary".split(),
    }


def test_the_page_needs_no_network_and_reads_plainly(spec: ExpectedWorkSpec) -> None:
    page = render_html(confirmed_report(spec, 3, 2, 22))
    assert not re.search(r"https?:|//|src=|href=|@import|url\(", page)
    jargon = r"\b(LoRA|grounding|IR|fail-closed|disposition|obligation|snapshot)\b"
    assert not re.search(jargon, page, re.IGNORECASE)


# -- the 300-item rehearsal --------------------------------------------------


def rehearsal() -> dict[str, Any]:
    """300 arrivals with planted problems and the answer for each line."""

    rows: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    truth: list[tuple[Disposition, str]] = []
    claims: list[dict[str, Any]] = []
    false_claims: set[str] = set()

    def plant(
        place: Disposition,
        reason: str,
        made: Any = (),
        said: Any = None,
        false: bool = False,
        **change: Any,
    ) -> int:
        n = len(rows) + 1
        rows.append(arrival(n, **change))
        records.extend(record(n, **m) for m in made)
        truth.append((place, reason))
        if said:
            claims.append(
                {
                    "obligation_id": rows[-1]["referral_id"],
                    "worker_kind": "agent",
                    "claimed_status": said,
                    "claimed_at": "2026-03-10T09:00:00Z",
                }
            )
        if false:
            false_claims.add(rows[-1]["referral_id"])
        return n

    late = {"due_at": "2026-03-09T17:00:00Z"}
    for _ in range(268):
        plant(D.NEWLY_CONFIRMED, "all_fields_match", [{}], said="done")
    for _ in range(8):
        plant(
            D.ALREADY_SATISFIED, "already_there", [{"entered_at": "2026-02-01 10:00"}]
        )
    for n in range(6):
        said = "done" if n == 0 else None
        plant(D.OPEN_WITHIN_DEADLINE, "not_there_yet", said=said, false=n == 0)
    for n in range(5):  # never started, though a worker said done for three
        said = "completed" if n < 3 else None
        plant(D.OVERDUE_UNCONFIRMED, "past_deadline", said=said, false=n < 3, **late)
    for wrong in (
        {"name": "Another Person"},
        {"dob": "03/04/1980"},
        {"procedure": "PX-9999"},
        {"estimated_cost": "$125.00"},
    ):
        plant(D.NEEDS_REVIEW, "fields_differ", [wrong], said="success", false=True)
    for _ in range(2):
        twice = [{}, {"record_no": f"R{len(rows) + 1}-again"}]
        plant(D.NEEDS_REVIEW, "duplicate_records", twice, said="done", false=True)
    for _ in range(2):  # the same id sent twice, with no link between them
        plant(D.NEEDS_REVIEW, "repeated_id", referral_id="REF-TWICE")
    for _ in range(3):
        plant(D.VALIDLY_CLOSED_OR_REPEAT, "closed_at_intake", intake_status="cancelled")
    for n in (1, 2):
        plant(D.VALIDLY_CLOSED_OR_REPEAT, "repeat", repeat_of=f"REF-{n:04d}")
    records.extend(
        record(n, record_no=f"ROGUE-{n}", external_ref=f"X-{n}") for n in range(4)
    )
    order = list(range(len(rows)))
    random.Random(17).shuffle(order)
    random.Random(18).shuffle(records)
    return {
        "rows": [rows[n] for n in order],
        "truth": [truth[n] for n in order],
        "records": records,
        "claims": claims,
        "false_claims": false_claims,
    }


def test_300_item_rehearsal(spec: ExpectedWorkSpec, record_property: Any) -> None:
    data = rehearsal()
    assert len(data["rows"]) == 300
    start = time.perf_counter()
    report = build_report(
        spec,
        data["rows"],
        SnapshotDestinationReader(spec, data["records"]),
        now=NOW,
        worker_claims=parse_worker_claims(data["claims"]),
        seed=3,
    )
    page = render_html(report)
    body = report.model_dump_json()
    elapsed = time.perf_counter() - start
    record_property("elapsed_ms", round(elapsed * 1000, 1))
    print(f"\nrehearsal: {elapsed * 1000:.1f} ms")
    assert elapsed < 5.0

    items = report.accounting.items
    assert [(i.disposition, i.reason) for i in items] == data["truth"]
    planted = Counter(place for place, _ in data["truth"])
    assert report.counts_by_disposition == {d: planted[d] for d in D}
    assert sum(report.counts_by_disposition.values()) == 300
    unmatched = report.accounting.unmatched_destination_records
    assert sorted(unmatched or ()) == [f"ROGUE-{n}" for n in range(4)]
    overlay = report.worker_overlay
    assert overlay is not None
    flagged = {
        c.claim.obligation_id for c in overlay.claims if c.false_completion_claim
    }
    assert flagged == data["false_claims"] and len(flagged) == 10
    assert overlay.false_completion_items == 10

    assert report.report_sha256 == report.content_sha256()
    assert json.loads(body)["report_sha256"] == report.report_sha256
    assert report.report_sha256 in page
    bar = re.findall(r"<b>(\d+)</b>([^<]+)", page)
    assert bar == [
        ("300", "received"),
        ("268", "done &amp; confirmed"),
        ("8", "already present"),
        ("6", "open"),
        ("5", "overdue"),
        ("8", "needs review"),
        ("5", "repeats/closed"),
    ]


# -- a held-out second domain ------------------------------------------------


def po(n: int, **changes: Any) -> dict[str, Any]:
    return {
        "ticket": f"T{n}",
        "vendor": "Example Supply Ltd",
        "po": f"4500-{n:03d}",
        "order_total": 980.5 + n,
        "deliver_by": "05/04/2026",
        "cost_centre": f"CC {n}",
        "logged": "2026-03-09 08:00",
        "buyer": "purchasing",
        **changes,
    }


def po_record(n: int, uid: Any = None, **doc: Any) -> dict[str, Any]:
    return {
        "uid": uid if uid is not None else 7000 + n,
        "party": {"label": "EXAMPLE SUPPLY LTD"},
        "doc": {
            "number": f"4500{n:03d}",
            "gross": f"{980.5 + n:.2f} EUR",
            "delivery": "5 Apr 2026",
            **doc,
        },
        "ledger": {"centre": f"cc-{n}"},
    }


def test_held_out_domain_runs_on_the_same_engine(orders: ExpectedWorkSpec) -> None:
    cases = [
        (po(1), [po_record(1)], D.NEWLY_CONFIRMED),
        (po(2), [], D.OPEN_WITHIN_DEADLINE),
        (po(3, logged="2026-03-08 11:59"), [], D.OVERDUE_UNCONFIRMED),
        (po(4), [po_record(4, delivery="4 May 2026")], D.NEEDS_REVIEW),
        (po(5), [po_record(5), po_record(5, 8005)], D.NEEDS_REVIEW),
        (po(6, state="Withdrawn"), [], D.VALIDLY_CLOSED_OR_REPEAT),
        (po(7, same_as="T1"), [], D.VALIDLY_CLOSED_OR_REPEAT),
        # Same order number, another supplier: not this order.
        (
            po(8, vendor="Other Goods Ltd"),
            [po_record(8)],
            D.OPEN_WITHIN_DEADLINE,
        ),
    ]
    records = [r for _, made, _ in cases for r in made]
    accounting = account(orders, [row for row, _, _ in cases], records)
    assert [i.disposition for i in accounting.items] == [want for _, _, want in cases]
    assert accounting.items[3].differing_fields == ("deliver_by",)
    assert accounting.unmatched_destination_records == ("7008",)


def test_the_engine_names_neither_domain(
    spec: ExpectedWorkSpec, orders: ExpectedWorkSpec
) -> None:
    root = Path(expected_work.__file__).parent
    source = "\n".join(p.read_text(encoding="utf-8") for p in root.glob("*.py"))
    words = {
        value
        for s in (spec, orders)
        for v in (*s.match_keys, *s.fields)
        for value in (v.name, v.arrival_column, v.destination_column)
    } - {"name", "note", "total"}
    words |= {spec.id_field, "referral", "purchase", "invoice", "patient"}
    assert [w for w in sorted(words) if re.search(rf"\b{re.escape(w)}\b", source)] == []


# -- the command -------------------------------------------------------------


def run_cli(tmp_path: Path, *extra: str, **files: Any) -> int:
    for name, rows in files.items():
        (tmp_path / f"{name}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
        )
    argv = ["expected-reconcile", "--spec", str(FIXTURES / "referral_intake.yaml")]
    argv += ["--arrivals", str(tmp_path / "arrivals.jsonl")]
    argv += ["--destination", str(tmp_path / "destination.jsonl")]
    if "log" in files:
        argv += ["--worker-log", str(tmp_path / "log.jsonl")]
    argv += ["--now", NOW.isoformat(), *extra]
    args = build_parser().parse_args(argv)
    return int(args.func(args))


@pytest.mark.parametrize(
    ("rows", "records", "said", "code"),
    [
        ([arrival(1), arrival(2)], [record(1)], None, 0),
        ([arrival(1)], [record(1), record(9)], [1], 0),
        ([arrival(1), arrival(2)], [record(1)], [2], 1),
        ([arrival(1, due_at="2026-03-01")], [], None, 1),
        ([arrival(1)], [record(1, name="Other")], None, 1),
    ],
)
def test_cli_exit_codes(
    tmp_path: Path, rows: Any, records: Any, said: Any, code: int
) -> None:
    files = {"arrivals": rows, "destination": records}
    if said:
        files["log"] = [
            {"obligation_id": f"REF-{n:04d}", "claimed_status": "done"} for n in said
        ]
    assert run_cli(tmp_path, **files) == code


def test_cli_writes_both_reports_and_the_log_changes_no_result(
    tmp_path: Path, capsys: Any
) -> None:
    data = rehearsal()
    files = {"arrivals": data["rows"], "destination": data["records"]}
    out, page = tmp_path / "r.json", tmp_path / "r.html"
    plain = tmp_path / "plain.json"
    assert run_cli(tmp_path, "--out-json", str(plain), **files) == 1
    files["log"] = data["claims"]
    paths = ("--out-json", str(out), "--out-html", str(page))
    assert run_cli(tmp_path, *paths, "--sample-size", "30", **files) == 1
    told, untold = json.loads(out.read_text()), json.loads(plain.read_text())
    assert json.dumps(told["accounting"]) == json.dumps(untold["accounting"])
    assert untold["worker_overlay"] is None
    assert len(told["spot_check"]["sample_ids"]) == 30
    assert told["report_sha256"] in page.read_text(encoding="utf-8")
    assert out.stat().st_mode & 0o077 == 0
    printed = capsys.readouterr().out
    assert (
        "300 received | 268 done & confirmed | 8 already present | 6 open | "
        "5 overdue | 8 needs review | 5 repeats/closed" in printed
    )
    assert "False worker completion claims: 10" in printed


@pytest.mark.parametrize(
    ("extra", "files"),
    [
        ((), {"arrivals": []}),
        ((), {"arrivals": [{**arrival(1), "referral_id": " "}]}),
        ((), {"arrivals": [["not", "an", "object"]]}),
        ((), {"log": [{"claimed_status": "done"}]}),
        (("--now", "2026-03-10T12:00:00"), {}),
        (("--now", "today"), {}),
        (("--sample-size", "-1"), {}),
        (("--spec", "nowhere.yaml"), {}),
        (("--destination", "nowhere.json"), {}),
        (("--out-html", "{tmp}/arrivals.jsonl"), {}),
        (("--out-html", "{tmp}/out.json"), {}),
        (("--out-html", "{tmp}/no/such/dir.html"), {}),
    ],
)
def test_cli_refuses_unusable_input(
    tmp_path: Path, extra: Any, files: Any, capsys: Any
) -> None:
    out = tmp_path / "out.json"
    files = {"arrivals": [arrival(1)], "destination": [record(1)], **files}
    more = [e.replace("{tmp}", str(tmp_path)) for e in extra]
    assert run_cli(tmp_path, "--out-json", str(out), *more, **files) == 3
    assert "expected-reconcile: " in capsys.readouterr().err
    assert not out.exists()
    kept = (tmp_path / "arrivals.jsonl").read_text()
    assert len(kept.splitlines()) == len(files["arrivals"])


def test_the_log_is_opened_only_after_the_accounting(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    steps: list[str] = []
    load, judge = expected_work.load_rows, expected_work.reconcile_arrivals

    def loading(path: Any, *, wrapper: str) -> Any:
        steps.append(wrapper)
        return load(path, wrapper=wrapper)

    def judging(*args: Any, **named: Any) -> Any:
        done = judge(*args, **named)
        steps.append("accounted")
        return done

    monkeypatch.setattr(expected_work, "load_rows", loading)
    monkeypatch.setattr(expected_work, "reconcile_arrivals", judging)
    bad_log = [{"claimed_status": "done"}]
    files = {"arrivals": [arrival(1)], "destination": [record(1)], "log": bad_log}
    assert run_cli(tmp_path, **files) == 3
    assert steps == ["arrivals", "accounted", "claims"]
    assert "worker log entry 1" in capsys.readouterr().err
    # With both unusable, the arrival is what stops the run.
    files["arrivals"] = [arrival(1, referral_id=" ")]
    assert run_cli(tmp_path, **files) == 3
    assert "arrival 1 has no" in capsys.readouterr().err


@pytest.mark.parametrize("old", [True, False])
@pytest.mark.parametrize("step", ["stage", "replace"])
def test_a_failed_write_leaves_both_reports_as_they_were(
    tmp_path: Path, monkeypatch: Any, capsys: Any, step: str, old: bool
) -> None:
    out, page = tmp_path / "r.json", tmp_path / "r.html"
    if old:
        out.write_text("old json")
        page.write_text("old page")
    stage, replace = cli_expected_reconcile._temporary, os.replace

    def staging(path: Path) -> Path:
        if path == page:
            raise OSError("disk full")
        return stage(path)

    def replacing(source: Any, target: Any) -> None:
        if target == page:
            assert out.read_text().startswith("{")  # the first one was replaced
            raise OSError("disk full")
        replace(source, target)

    if step == "stage":
        monkeypatch.setattr(cli_expected_reconcile, "_temporary", staging)
    else:
        monkeypatch.setattr(cli_expected_reconcile.os, "replace", replacing)
    files = {"arrivals": [arrival(1)], "destination": [record(1)]}
    paths = ("--out-json", str(out), "--out-html", str(page))
    assert run_cli(tmp_path, *paths, **files) == 3
    assert "disk full" in capsys.readouterr().err
    left = {p.name for p in tmp_path.iterdir()} - {
        "arrivals.jsonl",
        "destination.jsonl",
    }
    assert left == ({"r.json", "r.html"} if old else set())
    if old:
        assert (out.read_text(), page.read_text()) == ("old json", "old page")


def test_a_failed_recovery_says_where_the_old_report_is(
    tmp_path: Path, monkeypatch: Any
) -> None:
    out, page = tmp_path / "r.json", tmp_path / "r.html"
    out.write_text("old json")
    replace, calls = os.replace, []

    def once(source: Any, target: Any) -> None:
        calls.append(target)
        if len(calls) > 1:
            raise OSError("disk gone")
        replace(source, target)

    monkeypatch.setattr(cli_expected_reconcile.os, "replace", once)
    with pytest.raises(OSError, match="r.json is new but the other report isn't") as e:
        cli_expected_reconcile._publish({out: "new json", page: "new page"})
    (kept,) = tmp_path.glob(".r.json.*")
    assert kept.read_text() == "old json" and str(kept) in str(e.value)
    assert not page.exists()


def test_bad_files_and_specs_are_refused(tmp_path: Path) -> None:
    for text in ('{"a": 1, "a": 2}', '{"a": NaN}', '{"a": 1', "3"):
        path = tmp_path / "x.jsonl"
        path.write_text(text + "\n")
        with pytest.raises(ExpectedWorkError):
            expected_work.load_rows(path, wrapper="arrivals")
    good = (FIXTURES / "referral_intake.yaml").read_text()
    for before, after in (
        ("kind: amount", "kind: money"),
        ("title:", "titel:"),
        ("deadline_field: due_at", "timezone: UTC"),
        ("closed_values: [cancelled, closed]", "timezone: UTC"),
        ("owner_field: owner", "timezone: Nowhere/Land"),
        ("name: birth_date", "name: patient_name"),
    ):
        assert before in good
        path = tmp_path / "spec.yaml"
        path.write_text(good.replace(before, after))
        with pytest.raises(ExpectedWorkError):
            ExpectedWorkSpec.load(path)


def _yaml_twice(before: str, extra: str) -> str:
    good = (FIXTURES / "referral_intake.yaml").read_text()
    assert before in good
    return good.replace(before, f"{extra}{before}")


@pytest.mark.parametrize(
    ("text", "key"),
    [
        (_yaml_twice("\nfields:", "\nfields: [{name: estimate}]"), "fields"),
        (_yaml_twice("\nmatch_keys:", "\nmatch_keys: [{name: x}]"), "match_keys"),
        (_yaml_twice("\nfields:", '\n"fields": [{name: estimate}]'), "fields"),
        (_yaml_twice("kind: amount", "kind: text, "), "kind"),
        (_yaml_twice("required: false", "required: true, "), "required"),
        (
            _yaml_twice("  record_id_field:", "  record_id_field: x\n"),
            "record_id_field",
        ),
        (_yaml_twice("\nowner_field:", "\nowner_field: x"), "owner_field"),
    ],
)
def test_a_yaml_spec_that_names_something_twice_is_refused(
    tmp_path: Path, text: str, key: str
) -> None:
    path = tmp_path / "spec.yaml"
    path.write_text(text)
    with pytest.raises(ExpectedWorkError, match=f"'{key}' is given twice"):
        ExpectedWorkSpec.load(path)


def test_a_yaml_merge_cannot_hide_a_check(tmp_path: Path) -> None:
    path = tmp_path / "spec.yaml"
    path.write_text(
        _yaml_twice("  - {name: estimate,", "  - &a {name: base}\n").replace(
            "{name: phone_note,", "{<<: *a, name: phone_note,"
        )
    )
    with pytest.raises(ExpectedWorkError, match="merge key"):
        ExpectedWorkSpec.load(path)


@pytest.mark.parametrize("suffix", [".json", ".JSON", ".yaml"])
def test_a_json_spec_that_names_something_twice_is_refused(
    tmp_path: Path, spec: ExpectedWorkSpec, suffix: str
) -> None:
    good = json.dumps(spec.model_dump(mode="json", exclude_none=True))
    path = tmp_path / f"spec{suffix}"
    path.write_text(good)
    assert ExpectedWorkSpec.load(path) == spec
    for before, extra in (
        ('"fields":', '"fields": [{"name": "estimate"}], '),
        ('"match_keys":', '"match_keys": [{"name": "x"}], '),
        ('"kind": "amount"', '"kind": "text", '),
        ('"required": false', '"required": true, '),
        ('"record_id_field":', '"record_id_field": "x", '),
    ):
        assert good.count(before) == 1
        twice = good.replace(before, extra + before)
        path.write_text(twice)
        with pytest.raises(ExpectedWorkError, match="twice"):
            ExpectedWorkSpec.load(path)
        for given in (twice, twice.encode(), bytearray(twice.encode())):
            with pytest.raises(ExpectedWorkError, match="twice"):
                ExpectedWorkSpec.model_validate_json(given)
    assert ExpectedWorkSpec.model_validate_json(good) == spec
    assert ExpectedWorkSpec.model_validate_json(good.encode(), strict=True) == spec
    for bad in ("{", "[" * 100_000, '{"title": NaN}', "{}"):
        with pytest.raises(ValueError):
            ExpectedWorkSpec.model_validate_json(bad)


def test_decimals_and_local_times_are_kept_as_written(tmp_path: Path) -> None:
    path = tmp_path / "x.json"
    path.write_text('{"arrivals": [{"v": 12345678901234567.10}]}')
    (row,) = expected_work.load_rows(path, wrapper="arrivals")
    assert row["v"] == "12345678901234567.10"
    raw = ExpectedWorkSpec.load(FIXTURES / "purchase_orders.yaml").model_dump()
    local = ExpectedWorkSpec.model_validate({**raw, "timezone": "America/Toronto"})
    due = local.deadline({"logged": "2026-01-10 08:00"})
    assert due == datetime(2026, 1, 10, 13, tzinfo=timezone.utc) + timedelta(hours=48)


def test_one_listed_record_cannot_confirm_two_arrivals_via_label_cross_match() -> None:
    """One listed record R2 must not confirm A (label R1, own R2) and B (label R2, own R3)."""
    spec = ExpectedWorkSpec.load(FIXTURES / "referral_intake.yaml")
    now = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    arrivals = [
        {
            "referral_id": "REF-A",
            "patient_name": "Alice One",
            "birth_date": "1980-01-01",
            "procedure_code": "CPT-1",
            "estimate": "100.00",
            "received_at": "2026-03-09T09:00:00Z",
            "due_at": "2026-03-11T09:00:00Z",
        },
        {
            "referral_id": "REF-B",
            "patient_name": "Bob Two",
            "birth_date": "1982-02-02",
            "procedure_code": "CPT-2",
            "estimate": "200.00",
            "received_at": "2026-03-09T09:00:00Z",
            "due_at": "2026-03-11T09:00:00Z",
        },
    ]

    class _CrossMatchReader:
        def read(
            self, obligation_id: str, lookup_keys: Mapping[str, str]
        ) -> DestinationObservation:
            _ = lookup_keys
            if obligation_id == "REF-A":
                return DestinationObservation(
                    status="found",
                    matched_record_ids=("R1",),
                    original_record_ids=("R2",),
                    fields={
                        "patient_name": "Alice One",
                        "birth_date": "01/01/1980",
                        "procedure_code": "CPT-1",
                        "estimate": "100.00",
                    },
                    record_created_at="2026-03-09T10:00:00Z",
                    observed_at="2026-03-10T11:00:00Z",
                )
            return DestinationObservation(
                status="found",
                matched_record_ids=("R2",),
                original_record_ids=("R3",),
                fields={
                    "patient_name": "Bob Two",
                    "birth_date": "02/02/1982",
                    "procedure_code": "CPT-2",
                    "estimate": "200.00",
                },
                record_created_at="2026-03-09T10:00:00Z",
                observed_at="2026-03-10T11:00:00Z",
            )

        def list_record_ids(self) -> tuple[str, ...]:
            return ("R2",)

    report = build_report(spec, arrivals, _CrossMatchReader(), now=now)
    by_id = {item.obligation_id: item for item in report.accounting.items}
    assert by_id["REF-A"].disposition is Disposition.NEEDS_REVIEW
    assert by_id["REF-B"].disposition is Disposition.NEEDS_REVIEW
    assert by_id["REF-A"].reason == "shared_record"
    assert by_id["REF-B"].reason == "shared_record"
    assert report.needs_attention is True


def test_lowercase_t_compact_timestamp_not_treated_as_bare_date() -> None:
    """20260309t080000Z parses as 08:00 UTC and conflicts with a 09:30 already-present record."""
    spec = ExpectedWorkSpec.load(FIXTURES / "referral_intake.yaml")
    now = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    arrivals = [
        {
            "referral_id": "REF-LOWT",
            "patient_name": "Compact Time",
            "birth_date": "1985-05-05",
            "procedure_code": "CPT-5",
            "estimate": "50.00",
            "received_at": "20260309t080000Z",
            "due_at": "2026-03-11T09:00:00Z",
        }
    ]

    class _AlreadyReader:
        def read(
            self, obligation_id: str, lookup_keys: Mapping[str, str]
        ) -> DestinationObservation:
            _ = (obligation_id, lookup_keys)
            return DestinationObservation(
                status="found",
                matched_record_ids=("R9",),
                original_record_ids=("R9",),
                fields={
                    "patient_name": "Compact Time",
                    "birth_date": "05/05/1985",
                    "procedure_code": "CPT-5",
                    "estimate": "50.00",
                },
                record_created_at="2026-03-09T09:30:00Z",
                observed_at="2026-03-10T11:00:00Z",
                already_present_before_arrival=True,
            )

        def list_record_ids(self) -> tuple[str, ...]:
            return ("R9",)

    report = build_report(spec, arrivals, _AlreadyReader(), now=now)
    item = report.accounting.items[0]
    assert item.disposition is Disposition.NEEDS_REVIEW
    assert item.reason == "times_conflict"


def test_future_closed_arrival_routes_to_needs_review() -> None:
    """A closed arrival whose received_at is after now routes to times_conflict."""
    spec = ExpectedWorkSpec.load(FIXTURES / "referral_intake.yaml")
    now = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    arrivals = [
        {
            "referral_id": "REF-FUT-CLOSED",
            "patient_name": "Future Closed",
            "birth_date": "1985-05-05",
            "procedure_code": "CPT-5",
            "estimate": "50.00",
            "received_at": "2026-03-12T09:00:00Z",
            "due_at": "2026-03-14T09:00:00Z",
            "intake_status": "cancelled",
        }
    ]
    reader = SnapshotDestinationReader(spec, ())
    report = build_report(spec, arrivals, reader, now=now)
    item = report.accounting.items[0]
    assert item.disposition is Disposition.NEEDS_REVIEW
    assert item.reason == "times_conflict"
    assert report.needs_attention is True


def test_blank_listed_id_classified_as_uncertain_when_unnamed_match_exists() -> None:
    """A blank listed screen ID is uncertain, not unmatched, when an arrival matched an unnamed record."""
    spec = ExpectedWorkSpec.load(FIXTURES / "referral_intake.yaml")
    now = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    arrivals = [
        {
            "referral_id": "REF-BLANK",
            "patient_name": "Blank ID",
            "birth_date": "1985-05-05",
            "procedure_code": "CPT-5",
            "estimate": "50.00",
            "received_at": "2026-03-09T09:00:00Z",
            "due_at": "2026-03-11T09:00:00Z",
        }
    ]

    class _BlankIdReader:
        def read(
            self, obligation_id: str, lookup_keys: Mapping[str, str]
        ) -> DestinationObservation:
            _ = (obligation_id, lookup_keys)
            return DestinationObservation(
                status="found",
                matched_record_ids=("   ",),
                original_record_ids=(None,),
                fields={
                    "patient_name": "Blank ID",
                    "birth_date": "05/05/1985",
                    "procedure_code": "CPT-5",
                    "estimate": "50.00",
                },
                record_created_at="2026-03-09T10:00:00Z",
                observed_at="2026-03-10T11:00:00Z",
            )

        def list_record_ids(self) -> tuple[str, ...]:
            return ("   ",)

    report = build_report(spec, arrivals, _BlankIdReader(), now=now)
    assert report.accounting.items[0].disposition is Disposition.NEEDS_REVIEW
    assert report.accounting.items[0].reason == "no_record_id"
    assert report.accounting.unmatched_destination_records == ()
    assert report.accounting.uncertain_destination_records == ("   ",)


def test_underscore_separator_timestamp_not_treated_as_bare_date() -> None:
    """20260309_080000Z is a timestamp, never a bare date."""
    from openadapt_flow.expected_work.spec import is_bare_date

    assert is_bare_date("2026-03-09") is True
    assert is_bare_date("20260309") is True
    assert is_bare_date("20260309_080000Z") is False
    assert is_bare_date("20260309t080000z") is False

    spec = ExpectedWorkSpec.load(FIXTURES / "referral_intake.yaml")
    now = datetime(2026, 3, 9, 12, 0, tzinfo=timezone.utc)
    arrivals = [
        {
            "referral_id": "REF-UNDERSCORE",
            "patient_name": "Underscore Time",
            "birth_date": "1985-05-05",
            "procedure_code": "CPT-5",
            "estimate": "50.00",
            "received_at": "2026-03-09T07:00:00Z",
            "due_at": "20260309_080000z",
        }
    ]
    report = build_report(spec, arrivals, SnapshotDestinationReader(spec, ()), now=now)
    assert report.accounting.items[0].disposition is Disposition.OVERDUE_UNCONFIRMED


def test_single_observation_cannot_own_two_distinct_listed_records() -> None:
    """An observation with original ID R2 and label R1 owns only R2; R1 stays unmatched."""
    spec = ExpectedWorkSpec.load(FIXTURES / "referral_intake.yaml")
    now = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    arrivals = [
        {
            "referral_id": "REF-OWN",
            "patient_name": "Single Owner",
            "birth_date": "1985-05-05",
            "procedure_code": "CPT-5",
            "estimate": "50.00",
            "received_at": "2026-03-09T09:00:00Z",
            "due_at": "2026-03-11T09:00:00Z",
        }
    ]

    class _DualNameReader:
        def read(
            self, obligation_id: str, lookup_keys: Mapping[str, str]
        ) -> DestinationObservation:
            _ = (obligation_id, lookup_keys)
            return DestinationObservation(
                status="found",
                matched_record_ids=("R1",),
                original_record_ids=("R2",),
                fields={
                    "patient_name": "Single Owner",
                    "birth_date": "05/05/1985",
                    "procedure_code": "CPT-5",
                    "estimate": "50.00",
                },
                record_created_at="2026-03-09T10:00:00Z",
                observed_at="2026-03-10T11:00:00Z",
            )

        def list_record_ids(self) -> tuple[str, ...]:
            return ("R1", "R2")

    report = build_report(spec, arrivals, _DualNameReader(), now=now)
    assert report.accounting.items[0].disposition is Disposition.NEWLY_CONFIRMED
    assert report.accounting.unmatched_destination_records == ("R1",)
    page = render_html(report)
    assert "R2 (shown as R1)" in page


def test_publish_cleanup_attempts_all_remaining_deletions_before_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One blocked backup deletion must not skip deleting the other backup."""
    out_json = tmp_path / "r.json"
    out_html = tmp_path / "r.html"
    out_json.write_text("old-j", encoding="utf-8")
    out_html.write_text("old-h", encoding="utf-8")
    real_unlink = Path.unlink
    failed_once = False
    unlinked: list[str] = []

    def _flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        nonlocal failed_once
        if self.name.startswith(".r.") and self.exists():
            if not failed_once:
                failed_once = True
                raise OSError("blocked once")
            unlinked.append(self.name)
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _flaky_unlink)
    with pytest.raises(OSError, match="blocked once"):
        cli_expected_reconcile._publish({out_json: "new-j", out_html: "new-h"})
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".r.")]
    assert len(leftovers) == 1
    assert len(unlinked) >= 1


def test_publish_lock_does_not_self_deadlock_on_directory_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two aliases to the same directory (case alias or symlink) lock the inode once."""
    real_dir = tmp_path / "reports"
    real_dir.mkdir()
    upper_dir = tmp_path / "REPORTS"
    alias_dir = tmp_path / "REPORTS_LINK"
    alias_dir.symlink_to(real_dir)

    # Real case-insensitive directory alias when the filesystem is case-insensitive
    # (macOS/Windows): both paths have distinct Path.resolve() strings yet the same inode.
    if upper_dir.exists() and os.path.samefile(real_dir, upper_dir):
        assert str(real_dir.resolve()) != str(upper_dir.resolve())
        out_json = real_dir / "r.json"
        out_html = upper_dir / "r.html"
        cli_expected_reconcile._publish({out_json: "j", out_html: "h"})
        assert out_json.read_text(encoding="utf-8") == "j"
        assert (real_dir / "r.html").read_text(encoding="utf-8") == "h"
        assert sorted(p.name for p in real_dir.iterdir()) == ["r.html", "r.json"]
        out_json.unlink()
        (real_dir / "r.html").unlink()

    # Deterministic check on all OSes (including case-sensitive Linux): two distinct
    # resolved paths sharing the same (st_dev, st_ino) must trigger exactly one flock.
    if cli_expected_reconcile.fcntl is not None:
        other_dir = tmp_path / "reports_other"
        other_dir.mkdir()
        real_resolved = real_dir.resolve()
        other_resolved = other_dir.resolve()
        real_stat = os.stat
        shared_st = real_stat(real_resolved)
        locked_fds: list[int] = []
        real_flock = cli_expected_reconcile.fcntl.flock

        def _fake_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if Path(path) in (real_resolved, other_resolved):
                return shared_st
            return real_stat(path, *args, **kwargs)

        def _spy_flock(fd: int, op: int) -> None:
            if op == cli_expected_reconcile.fcntl.LOCK_EX:
                locked_fds.append(fd)
            real_flock(fd, op)

        monkeypatch.setattr(cli_expected_reconcile.os, "stat", _fake_stat)
        monkeypatch.setattr(cli_expected_reconcile.fcntl, "flock", _spy_flock)
        with cli_expected_reconcile._publish_lock(
            {real_dir / "a.json": "j", other_dir / "b.html": "h"}
        ):
            assert len(locked_fds) == 1

    out_json = real_dir / "r.json"
    out_html = alias_dir / "r.html"
    cli_expected_reconcile._publish({out_json: "j", out_html: "h"})
    assert out_json.read_text(encoding="utf-8") == "j"
    assert (real_dir / "r.html").read_text(encoding="utf-8") == "h"
    assert sorted(p.name for p in real_dir.iterdir()) == ["r.html", "r.json"]


def test_cli_refuses_physical_alias_overwriting_input_or_other_output(
    tmp_path: Path, capsys: Any
) -> None:
    """Physical aliases (case-insensitive dirs, hardlinks, symlinks) never clobber inputs or each other."""
    reports = tmp_path / "reports"
    reports.mkdir()
    arr = reports / "arrivals.jsonl"
    dst = reports / "destination.jsonl"
    arr.write_text(json.dumps(arrival(1)) + "\n", encoding="utf-8")
    dst.write_text(json.dumps(record(1)) + "\n", encoding="utf-8")
    original_dst = dst.read_text(encoding="utf-8")

    # Hardlink to input must be refused on all OSes.
    hardlink = reports / "dst_hardlink.jsonl"
    os.link(dst, hardlink)
    argv = [
        "expected-reconcile",
        "--spec",
        str(FIXTURES / "referral_intake.yaml"),
        "--arrivals",
        str(arr),
        "--destination",
        str(dst),
        "--now",
        NOW.isoformat(),
        "--out-json",
        str(hardlink),
    ]
    args = build_parser().parse_args(argv)
    assert int(args.func(args)) == 3
    assert dst.read_text(encoding="utf-8") == original_dst

    # Case-differing output filenames (ASCII and Unicode Greek) in the same physical dir.
    for left_name, right_name in (
        ("report.out", "REPORT.OUT"),
        ("Μαΐου.out", "Μαΐου.out".upper()),
    ):
        argv_case_out = [
            "expected-reconcile",
            "--spec",
            str(FIXTURES / "referral_intake.yaml"),
            "--arrivals",
            str(arr),
            "--destination",
            str(dst),
            "--now",
            NOW.isoformat(),
            "--out-json",
            str(reports / left_name),
            "--out-html",
            str(reports / right_name),
        ]
        args_case_out = build_parser().parse_args(argv_case_out)
        assert int(args_case_out.func(args_case_out)) == 3
        assert not (reports / left_name).exists()
        assert not (reports / right_name).exists()

    # Case-insensitive directory alias (macOS/Windows): REPORTS/destination.jsonl vs reports/destination.jsonl.
    upper_reports = tmp_path / "REPORTS"
    if upper_reports.exists() and os.path.samefile(reports, upper_reports):
        argv_upper_in = [
            "expected-reconcile",
            "--spec",
            str(FIXTURES / "referral_intake.yaml"),
            "--arrivals",
            str(arr),
            "--destination",
            str(dst),
            "--now",
            NOW.isoformat(),
            "--out-json",
            str(upper_reports / "destination.jsonl"),
        ]
        args_upper_in = build_parser().parse_args(argv_upper_in)
        assert int(args_upper_in.func(args_upper_in)) == 3
        assert dst.read_text(encoding="utf-8") == original_dst

        argv_upper_out = [
            "expected-reconcile",
            "--spec",
            str(FIXTURES / "referral_intake.yaml"),
            "--arrivals",
            str(arr),
            "--destination",
            str(dst),
            "--now",
            NOW.isoformat(),
            "--out-json",
            str(upper_reports / "both.out"),
            "--out-html",
            str(reports / "both.out"),
        ]
        args_upper_out = build_parser().parse_args(argv_upper_out)
        assert int(args_upper_out.func(args_upper_out)) == 3
        assert not (reports / "both.out").exists()
    _ = capsys.readouterr()


def test_publish_lock_windows_uses_global_mutex_and_stops_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows lock uses machine-wide Global\\ mutexes and stops if acquisition fails."""
    created: list[str] = []
    waited: list[int] = []
    released: list[int] = []
    closed: list[int] = []
    next_handle = 100

    class _FakeKernel32:
        fail_create = False
        wait_return = 0

        def CreateMutexW(self, _sa: Any, _own: bool, name: str) -> int:
            nonlocal next_handle
            created.append(name)
            if self.fail_create:
                return 0
            next_handle += 1
            return next_handle

        def WaitForSingleObject(self, handle: int, _timeout: int) -> int:
            waited.append(handle)
            return self.wait_return

        def ReleaseMutex(self, handle: int) -> int:
            released.append(handle)
            return 1

        def CloseHandle(self, handle: int) -> int:
            closed.append(handle)
            return 1

    fake_k32 = _FakeKernel32()
    fake_windll = type("_FakeWinDLL", (), {"kernel32": fake_k32})()
    monkeypatch.setattr(cli_expected_reconcile, "fcntl", None)
    monkeypatch.setattr(
        cli_expected_reconcile.ctypes, "windll", fake_windll, raising=False
    )

    real_dir = tmp_path / "win_reports"
    real_dir.mkdir()
    with cli_expected_reconcile._publish_lock(
        {real_dir / "a.json": "j", real_dir / "b.html": "h"}
    ):
        pass
    assert len(created) == 1
    assert created[0].startswith("Global\\OpenAdaptExpectedReconcile_")
    assert released == waited == closed and len(closed) == 1

    # Acquisition failure on CreateMutexW stops instead of publishing unlocked.
    fake_k32.fail_create = True
    with pytest.raises(OSError, match="CreateMutexW failed"):
        with cli_expected_reconcile._publish_lock(
            {real_dir / "a.json": "j", real_dir / "b.html": "h"}
        ):
            raise AssertionError("must not enter lock body")

    # Wait failure closes the handle without releasing an unowned mutex.
    fake_k32.fail_create = False
    fake_k32.wait_return = 0xFFFFFFFF
    released.clear()
    closed.clear()
    with pytest.raises(OSError, match="WaitForSingleObject failed"):
        with cli_expected_reconcile._publish_lock(
            {real_dir / "a.json": "j", real_dir / "b.html": "h"}
        ):
            raise AssertionError("must not enter lock body")
    assert released == []
    assert len(closed) == 1

    # Neither fcntl nor windll available: stops instead of yielding unlocked.
    monkeypatch.setattr(cli_expected_reconcile.ctypes, "windll", None, raising=False)
    with pytest.raises(OSError, match="no supported OS lock"):
        with cli_expected_reconcile._publish_lock(
            {real_dir / "a.json": "j", real_dir / "b.html": "h"}
        ):
            raise AssertionError("must not enter lock body")


def test_cli_propagates_unexpected_oserror_during_alias_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """An EIO during physical alias detection must abort (exit 3) instead of overwriting."""
    reports = tmp_path / "reports"
    reports.mkdir()
    arr = reports / "arrivals.jsonl"
    dst = reports / "destination.jsonl"
    arr.write_text(json.dumps(arrival(1)) + "\n", encoding="utf-8")
    dst.write_text(json.dumps(record(1)) + "\n", encoding="utf-8")
    original_dst = dst.read_text(encoding="utf-8")

    def _boom_samefile(_a: Any, _b: Any) -> bool:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(cli_expected_reconcile.os.path, "samefile", _boom_samefile)
    argv = [
        "expected-reconcile",
        "--spec",
        str(FIXTURES / "referral_intake.yaml"),
        "--arrivals",
        str(arr),
        "--destination",
        str(dst),
        "--now",
        NOW.isoformat(),
        "--out-json",
        str(reports / "out.json"),
    ]
    args = build_parser().parse_args(argv)
    assert int(args.func(args)) == 3
    assert dst.read_text(encoding="utf-8") == original_dst
    assert not (reports / "out.json").exists()
    _ = capsys.readouterr()
