"""Inputs that once got an approval they had not earned.

Each check has a control: the same files without the fault are approved.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from parity_testkit import (
    compare_args,
    event,
    link,
    obligation,
    observed,
    report,
    write_cases,
)

from openadapt_parity import (
    InputError,
    compare,
    link_events,
    parse_catalog,
    parse_events,
    parse_obligations,
    row_sha256,
)
from openadapt_parity.cli import main
from openadapt_parity.io import read_json, read_jsonl
from openadapt_parity.linker import to_cents
from openadapt_parity.parity import summarize


def run(folder: Path, legacy: str, candidate: str, *options: str) -> dict[str, Any]:
    """Compare two files with exactly this text, starting from an approved report."""
    write_cases(folder / "linked.json")
    args = compare_args(folder, [obligation()])
    assert main(args) == 0
    (folder / "legacy.jsonl").write_text(legacy)
    (folder / "candidate.jsonl").write_text(candidate)
    code = main([*args, *options])
    result: dict[str, Any] = json.loads((folder / "report.json").read_text())
    invalid = result["blocking_reasons"] == ["invalid_input"]
    assert code == (0 if result["cutover_approved"] else 2 if invalid else 1)
    return result


# Observed cases


def test_every_case_that_shows_a_rule_needs_a_record() -> None:
    cases = [observed(f"POL-{n}", "R1") for n in (1, 2, 3)]
    rows = [obligation(n) for n in (1, 2, 3)]
    assert report(rows, rows, cases=cases)["cutover_approved"]
    result = report(rows[:1], rows[:1], cases=cases)
    assert result["blocking_reasons"] == ["uncompared_observed_cases"]
    assert result["details"]["uncompared_observed_cases"] == [
        {"case_id": f"CASE-POL-{n}", "primary_key": f"POL-{n}", "rule_ids": ["R1"]}
        for n in (2, 3)
    ]
    assert "CASE-POL-3  R1" in summarize(result)
    # Leaving a row out of one file only is reported as that, and still blocks.
    result = report(rows, rows[:1], cases=cases)
    assert result["blocking_reasons"] == ["missing_obligations_in_candidate"]


def test_every_rule_on_a_case_needs_a_record() -> None:
    catalog = [{"market": "TX", "rule_id": rule} for rule in ("R1", "R2")]
    rows = [
        obligation(1),
        obligation(2, policy_id="POL-1", rule_id="R2"),
        obligation(3, rule_id="R2"),
    ]
    cases = [observed("POL-1", "R1", "R2")]
    assert report(rows, rows, catalog, cases)["cutover_approved"]
    kept = [rows[0], rows[2]]
    result = report(kept, kept, catalog, cases)
    assert result["blocking_reasons"] == ["uncompared_observed_cases"]
    assert result["details"]["uncompared_observed_cases"][0]["rule_ids"] == ["R2"]


def test_a_case_with_nothing_owed_needs_no_record() -> None:
    held, unbound = observed("POL-8"), observed("POL-9", amount_at_risk_cents=0)
    result = report(
        [obligation()], [obligation()], cases=[observed("POL-1", "R1"), held, unbound]
    )
    assert result["cutover_approved"]
    assert result["details"]["cases_without_rules_or_records"] == 2
    assert "2 cases show no rule" in summarize(result)
    paid = observed("POL-9", amount_at_risk_cents=5)
    result = report([obligation()], [obligation()], cases=[paid])
    assert result["blocking_reasons"] == ["uncompared_observed_cases"]


@pytest.mark.parametrize(
    ("name", "fields", "approved"),
    [
        # The file says which field names the case, so only that field counts.
        ("order_id", {"order_id": "7"}, True),
        ("order_id", {"orderNumber": 7}, True),
        ("order_id", {"metadata": {"order_id": "7"}}, True),
        ("order_id", {"ticket_id": "7"}, False),
        ("order_id", {"obligation_id": "7"}, True),
        # It does not say, so any field that can name a case counts.
        (None, {"order_id": "7"}, True),
        (None, {"obligation_id": "7"}, True),
        (None, {"producer_id": "7"}, False),
        (None, {"amount_cents": 7}, False),
    ],
)
def test_how_a_record_is_matched_to_a_case(
    name: str | None, fields: dict[str, Any], approved: bool
) -> None:
    rows = [obligation(**fields)]
    result = report(rows, rows, cases=[observed("7", "R1", name=name)])
    assert result["cutover_approved"] is approved


@pytest.mark.parametrize("names", [("order_id", "ticket_id"), (None, None)])
def test_one_record_does_not_cover_two_cases_with_equal_numbers(
    names: tuple[str | None, str | None],
) -> None:
    cases = [observed("7", "R1", name=name) for name in names]
    cases[1]["case_id"] = "CASE-ticket_id-7"
    rows = [obligation(order_id="7")]
    result = report(rows, rows, cases=cases)
    assert result["blocking_reasons"] == ["uncompared_observed_cases"]


def test_empty_and_repeated_cases_block() -> None:
    rows = [obligation()]
    result = report(rows, rows, cases=[])
    assert result["blocking_reasons"] == ["empty_cases_list"]
    case = observed("POL-1", "R1")
    assert report(rows, rows, cases=[case])["cutover_approved"]
    result = report(rows, rows, cases=[case, case])
    assert result["blocking_reasons"] == ["duplicate_case_ids"]
    assert result["details"]["duplicate_case_ids"] == ["CASE-POL-1"]


# Unreadable events


def compare_linked(document: dict[str, Any]) -> dict[str, Any]:
    rows = parse_obligations([("row", obligation())])
    catalog = parse_catalog([{"market": "TX", "rule_id": "R1"}])
    return compare(rows, rows, catalog, document)


def test_unreadable_events_block() -> None:
    good = event(1, fields={"state": "TX", "rule_id": "R1"}, policy_id="POL-1")
    assert compare_linked(link([good]))["cutover_approved"]

    events = parse_events([("1", good)])
    document = link_events(events, malformed_lines=[2])
    result = compare_linked(document)
    assert result["blocking_reasons"] == ["malformed_input_events_present"]
    assert result["details"]["malformed_input_events"] == 1
    assert "1 captured events could not be read" in summarize(result)
    # Taking the flag out does not hide the line, and neither does the count.
    assert not compare_linked({**document, "flagged_ambiguous_events": []})[
        "cutover_approved"
    ]
    del document["malformed_line_count"]
    assert not compare_linked(document)["cutover_approved"]

    other = {"policy_id": "POL-2"}
    for bad in (
        [{**event(2, **other), "timestamp": "yesterday"}],
        [event(2, **other), event(2, role="finance", **other)],
    ):
        result = compare_linked(link([good, *bad]))
        assert result["blocking_reasons"] == ["malformed_input_events_present"]

    # Readable, but not placed in a case. A person can resolve it.
    assert compare_linked(link([good, event(2)]))["cutover_approved"]


def test_a_cut_line_blocks_from_the_command_line(tmp_path: Path) -> None:
    good = event(1, fields={"state": "TX", "rule_id": "R1"}, policy_id="POL-1")
    events, linked = tmp_path / "events.jsonl", str(tmp_path / "linked.json")
    for text, code in ((json.dumps(good), 0), (json.dumps(good) + '\n{"ev', 1)):
        events.write_text(text)
        assert main(["link", str(events), "-o", linked]) == 0
        assert main(compare_args(tmp_path, [obligation()])) == code


# Positions in lists


@pytest.mark.parametrize(
    "critical", [[], ["account_id"], ["metadata.payees.account_id"]]
)
def test_an_account_moved_to_another_payee_blocks(critical: list[str]) -> None:
    def row(*payees: dict[str, Any]) -> list[dict[str, Any]]:
        return [obligation(metadata={"payees": list(payees)})]

    first = row({"name": "A", "account_id": "X"}, {"name": "B"})
    second = row({"name": "A"}, {"name": "B", "account_id": "X"})
    assert report(first, first, critical=critical)["cutover_approved"]
    result = report(first, second, critical=critical)
    assert result["blocking_reasons"] == ["structural_mismatch_detected"]
    fields = result["details"]["field_differences"][0]["fields"]
    assert fields[critical[-1] if critical else "account_id"] == {
        "legacy": {"metadata.payees[0].account_id": "X"},
        "candidate": {"metadata.payees[1].account_id": "X"},
    }


def test_only_the_positions_that_differ_are_reported() -> None:
    def row(*accounts: str) -> list[dict[str, Any]]:
        return [obligation(metadata={"payees": [{"account_id": a} for a in accounts]})]

    result = report(row("X", "Y", "Z"), row("X", "Z", "Y"))
    assert result["details"]["field_differences"][0]["fields"]["account_id"] == {
        "legacy": {
            "metadata.payees[1].account_id": "Y",
            "metadata.payees[2].account_id": "Z",
        },
        "candidate": {
            "metadata.payees[1].account_id": "Z",
            "metadata.payees[2].account_id": "Y",
        },
    }


# Exact JSON


def test_a_repeated_key_is_refused(tmp_path: Path) -> None:
    good = json.dumps(obligation())
    assert run(tmp_path, good, good)["cutover_approved"]
    amount = '"amount_cents": 50400'
    bad = good.replace(amount, f'"amount_cents": 99, {amount}')
    for legacy, candidate in ((good, bad), (bad, good), (bad, bad)):
        result = run(tmp_path, legacy, candidate)
        assert result["blocking_reasons"] == ["invalid_input"]
        assert 'repeats the key "amount_cents"' in result["details"]["input_errors"][0]
    nested = good.replace('"period":', '"period": "x", "period":')
    assert run(tmp_path, good, nested)["blocking_reasons"] == ["invalid_input"]


def test_a_repeated_key_is_refused_in_every_file(tmp_path: Path) -> None:
    path = tmp_path / "x.json"
    path.write_text('{"rules": [], "rules": []}')
    with pytest.raises(InputError, match='x.json: .*repeats the key "rules"'):
        read_json(path)
    path.write_text('{"a": 1}\n{"a": 1, "a": 2}\n')
    with pytest.raises(InputError, match='x.json:2: .*repeats the key "a"'):
        read_jsonl(path)
    malformed: list[int] = []
    assert [row for _, row in read_jsonl(path, malformed=malformed)] == [{"a": 1}]
    assert malformed == [2]


def balance(text: str) -> str:
    return json.dumps(obligation(metadata={"balance": 0})).replace(
        '"balance": 0', f'"balance": {text}'
    )


def test_a_cent_in_a_large_decimal_is_not_lost(tmp_path: Path) -> None:
    option = ("--critical-field", "metadata.balance")
    old, new = "100000000000000.01", "100000000000000.02"
    assert float(old) == float(new)
    for same in (old, "12.5", "1e3", "-0.0"):
        assert run(tmp_path, balance(same), balance(same), *option)["cutover_approved"]
    # Equal numbers, however they are written.
    assert run(tmp_path, balance(old), balance(old + "0"), *option)["cutover_approved"]

    result = run(tmp_path, balance(old), balance(new), *option)
    assert result["blocking_reasons"] == ["structural_mismatch_detected"]
    text = (tmp_path / "report.json").read_text()
    assert f'"legacy": {old}' in text and f'"candidate": {new}' in text
    # A number is not the string with the same digits.
    result = run(tmp_path, balance(old), balance(f'"{old}"'), *option)
    assert result["blocking_reasons"] == ["structural_mismatch_detected"]


def test_row_hash_keeps_every_digit(tmp_path: Path) -> None:
    path = tmp_path / "rows.jsonl"
    path.write_text(
        '{"a": 100000000000000.01}\n{"a": 100000000000000.02}\n'
        '{"a": "100000000000000.01"}\n{"a": 0.1}\n'
    )
    rows = [row for _, row in read_jsonl(path)]
    assert len({row_sha256(row) for row in rows}) == 4
    assert to_cents(rows[0]["a"]) == 10000000000000001
    # A number that a float holds is hashed as before.
    assert type(rows[3]["a"]) is float and rows[0]["a"] == Decimal("100000000000000.01")


# Invalid input


@pytest.mark.parametrize(
    "changes",
    [
        {"flagged_ambiguous_events": 1},
        {"flagged_ambiguous_events": None},
        {"flagged_ambiguous_events": {"reason": "malformed_json"}},
        {"flagged_ambiguous_events": ["malformed_json"]},
        {"malformed_line_count": "1"},
        {"cases": 1},
        {"cases": [1]},
        {"cases": [{"observed_rules": ["R1"]}]},
        {"cases": [{**observed(), "primary_key": 7}]},
        {"cases": [observed(primary_key_name=[])]},
        {"cases": [observed(amount_at_risk_cents="5")]},
        {"cases": [observed(observed_rule_markets=1)]},
    ],
)
def test_invalid_cases_replace_an_earlier_approval(
    tmp_path: Path, changes: dict[str, Any]
) -> None:
    write_cases(tmp_path / "linked.json", flagged_ambiguous_events=[])
    args = compare_args(tmp_path, [obligation()])
    assert main(args) == 0
    write_cases(tmp_path / "linked.json", **changes)
    with pytest.raises(InputError):
        compare_linked(json.loads((tmp_path / "linked.json").read_text()))
    assert main(args) == 2
    result = json.loads((tmp_path / "report.json").read_text())
    assert result["cutover_approved"] is False
    assert result["blocking_reasons"] == ["invalid_input"]


@pytest.mark.parametrize(
    "value", ["1e999", "1e99999999999999999999", "NaN", "9" * 5000, "[" * 200000]
)
def test_unusable_values_replace_an_earlier_approval(
    tmp_path: Path, value: str
) -> None:
    result = run(tmp_path, balance("1"), balance(value))
    assert result["blocking_reasons"] == ["invalid_input"]


def test_an_unexpected_error_replaces_an_earlier_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_cases(tmp_path / "linked.json")
    args = compare_args(tmp_path, [obligation()])
    assert main(args) == 0

    def fail(*_: Any) -> None:
        raise TypeError("surprise")

    monkeypatch.setattr("openadapt_parity.cli.compare", fail)
    assert main(args) == 2
    result = json.loads((tmp_path / "report.json").read_text())
    assert result["blocking_reasons"] == ["invalid_input"]
    assert "surprise" in result["details"]["input_errors"][0]


def test_a_lone_surrogate_does_not_stop_the_report(tmp_path: Path) -> None:
    good = json.dumps(obligation())
    extra = json.dumps(obligation(2, memo="\ud800"))
    result = run(tmp_path, good, f"{good}\n{extra}")
    assert result["blocking_reasons"] == ["extra_obligations_in_candidate"]
    assert result["details"]["extra_in_candidate"][0]["memo"] == "\ud800"


@pytest.mark.parametrize(
    "places",
    [
        {"market": "TX", "markets": ["TX", "CA"]},
        {"state": "TX", "states": ["TX", "CA"]},
        {"market": "TX", "state": "CA"},
    ],
)
def test_a_catalog_rule_says_its_markets_once(places: dict[str, Any]) -> None:
    with pytest.raises(InputError, match="has both"):
        parse_catalog([{"rule_id": "R1", **places}])
    for name, value in places.items():
        count = len(value) if isinstance(value, list) else 1
        assert len(parse_catalog([{"rule_id": "R1", name: value}])) == count


# Totals


def test_deltas_in_two_currencies_have_no_total() -> None:
    legacy = [obligation(1), obligation(2, currency="JPY")]
    candidate = [
        obligation(1, amount_cents=50401),
        obligation(2, currency="JPY", amount_cents=50399),
    ]
    result = report(legacy, candidate)
    assert result["summary"]["total_delta_cents"] is None
    assert result["summary"]["delta_by_currency"] == {"JPY": -1, "USD": 1}
    text = summarize(result)
    assert "mismatches, USD: +0.01" in text and "mismatches, JPY: -1" in text

    # Records in two currencies that all match have a total, which is zero.
    result = report(legacy, legacy)
    assert result["cutover_approved"]
    assert result["summary"]["total_delta_cents"] == 0
    assert result["summary"]["delta_by_currency"] == {}


def test_a_changed_currency_has_no_delta() -> None:
    result = report([obligation()], [obligation(currency="CAD")])
    assert result["mismatches"][0]["delta_cents"] is None
    assert result["summary"]["total_delta_cents"] is None
    assert result["summary"]["delta_by_currency"] == {"CAD": 50400, "USD": -50400}


# Linking


def amount_at_risk(*rows: tuple[str | None, dict[str, Any]]) -> int:
    events = [
        event(n, f"role_{n}", n, fields, policy_id="P", producer_id=producer)
        for n, (producer, fields) in enumerate(rows)
    ]
    cents: int = link(events)["cases"][0]["details"]["amount_at_risk_cents"]
    return cents


def test_amount_at_risk_adds_up_the_producers() -> None:
    first, second = {"commission_amount": "625.00"}, {"commission_amount": "271.54"}
    assert amount_at_risk(("A", first), ("B", second)) == 89654
    # Equal shares are two payouts. One payout seen again is not.
    assert amount_at_risk(("A", first), ("B", first)) == 125000
    assert amount_at_risk(("A", first), ("A", first), (None, first)) == 62500
    assert amount_at_risk(("A", first), (None, second)) == 89654
    override = {"override_amount": "84.00", "override_producer_id": "C"}
    other = {"override_amount": "20.00", "override_producer_id": "D"}
    assert amount_at_risk(("A", {**first, **override}), ("A", override)) == 70900
    assert amount_at_risk(("A", override), ("A", other)) == 10400


def test_amount_at_risk_does_not_depend_on_the_name_of_the_payee_key() -> None:
    rows = [
        event(n, fields={"fee_amount": fee}, order_id="O", vendor_id=vendor)
        for n, (vendor, fee) in enumerate([("A", "1.00"), ("B", "2.00"), ("B", "2.00")])
    ]
    assert link(rows)["cases"][0]["details"]["amount_at_risk_cents"] == 300


def test_case_ids_never_collide() -> None:
    keys = [
        {"order_id": "7"},
        {"order_id": "ticket_id-7"},
        {"order_id": "9:ticket_id-ticket_id-7"},
        {"ticket_id": "7"},
    ]
    for order in (keys, keys[::-1]):
        cases = link([event(n, **ids) for n, ids in enumerate(order)])["cases"]
        named = {
            (case["details"]["primary_key_name"], case["primary_key"]): case["case_id"]
            for case in cases
        }
        assert len(set(named.values())) == 4
        assert named["order_id", "ticket_id-7"] == "CASE-ticket_id-7"
        assert named["ticket_id", "7"].startswith("CASE-9:ticket_id-")
