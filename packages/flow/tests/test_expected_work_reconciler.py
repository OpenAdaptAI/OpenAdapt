"""The expected-work reconciler: every arrival accounted for, read-only.

All data is synthetic. Each planted case carries its own expected answer, set
where it is planted, so a test never asks the engine what is right.
"""

from __future__ import annotations

import ast
import copy
import json
import math
import pickle
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from openadapt_flow import expected_work
from openadapt_flow.expected_work import (
    Accounting,
    DestinationObservation,
    Disposition,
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
