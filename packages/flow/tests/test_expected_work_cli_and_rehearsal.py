"""Expected-work reconciler: 300-item rehearsal, second domain, and CLI publish tests."""

from __future__ import annotations

import json
import os
import random
import re
import time
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from openadapt_flow import cli_expected_reconcile, expected_work
from openadapt_flow.__main__ import build_parser
from openadapt_flow.expected_work import (
    DestinationObservation,
    Disposition,
    ExpectedWorkError,
    ExpectedWorkSpec,
    SnapshotDestinationReader,
    build_report,
    parse_worker_claims,
    render_html,
)
from tests.test_expected_work_reconciler import (
    FIXTURES,
    NOW,
    D,
    account,
    arrival,
    orders,
    po,
    po_record,
    record,
    spec,
)

__all__ = ["orders", "spec"]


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
