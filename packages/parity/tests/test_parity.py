from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from parity_testkit import (
    compare_args,
    event,
    obligation,
    observed,
    report,
    write_cases,
    write_lines,
)

from openadapt_parity import (
    InputError,
    parse_catalog,
    parse_obligations,
    row_sha256,
)
from openadapt_parity.cli import main
from openadapt_parity.parity import summarize


def coverage(result: dict[str, Any]) -> dict[tuple[str, str], str]:
    return {
        (row["market"], row["rule_id"]): row["status"] for row in result["coverage_map"]
    }


# Comparison


def test_identical_outputs_are_approved() -> None:
    result = report([obligation(1), obligation(2)], [obligation(2), obligation(1)])
    assert result["cutover_approved"] is True
    assert result["blocking_reasons"] == []
    assert result["coverage_map"] == [
        {
            "market": "TX",
            "rule_id": "R1",
            "status": "tested",
            "observed_count": 2,
            "mismatch_count": 0,
        }
    ]
    assert {
        "schema_version",
        "cutover_approved",
        "blocking_reasons",
        "summary",
        "coverage_map",
        "mismatches",
    } == set(result) - {"details"}


@pytest.mark.parametrize("delta", [1, -1, -12500])
def test_amount_mismatch_to_the_cent(delta: int) -> None:
    result = report(
        [obligation(1), obligation(2)],
        [obligation(1, amount_cents=50400 + delta), obligation(2)],
    )
    assert result["blocking_reasons"] == ["amount_mismatch_detected"]
    assert result["summary"]["total_delta_cents"] == delta
    assert result["mismatches"] == [
        {
            "obligation_id": "OBL-1",
            "market": "TX",
            "rule_id": "R1",
            "legacy_cents": 50400,
            "candidate_cents": 50400 + delta,
            "delta_cents": delta,
            "reason": "amount_mismatch",
        }
    ]
    assert coverage(result) == {("TX", "R1"): "mismatched"}


def test_offsetting_errors_still_block() -> None:
    result = report(
        [obligation(1), obligation(2)],
        [obligation(1, amount_cents=50401), obligation(2, amount_cents=50399)],
    )
    assert result["summary"]["total_delta_cents"] == 0
    assert result["summary"]["mismatches"] == 2
    assert not result["cutover_approved"]


@pytest.mark.parametrize(
    ("change", "reason", "blocker"),
    [
        ({"currency": "CAD"}, "currency_mismatch", "currency_mismatch_detected"),
        ({"status": "held"}, "status_mismatch", "status_mismatch_detected"),
        ({"producer_id": "PRD-2"}, "producer_mismatch", "attribute_mismatch_detected"),
        ({"policy_id": "POL-9"}, "policy_mismatch", "attribute_mismatch_detected"),
    ],
)
def test_other_fields_must_match(
    change: dict[str, str], reason: str, blocker: str
) -> None:
    result = report([obligation()], [obligation(**change)])
    assert [row["reason"] for row in result["mismatches"]] == [reason]
    assert result["blocking_reasons"] == [blocker]


def test_missing_and_extra_obligations() -> None:
    result = report(
        [obligation(1), obligation(2)], [obligation(1), obligation(3, amount_cents=7)]
    )
    assert result["summary"]["missing_in_candidate"] == 1
    assert result["summary"]["extra_in_candidate"] == 1
    assert result["blocking_reasons"] == [
        "missing_obligations_in_candidate",
        "extra_obligations_in_candidate",
    ]
    details = result["details"]
    assert [row["obligation_id"] for row in details["missing_in_candidate"]] == [
        "OBL-2"
    ]
    assert [row["obligation_id"] for row in details["extra_in_candidate"]] == ["OBL-3"]
    assert details["net_delta_cents_by_currency"] == {"USD": 7 - 50400}


def test_paying_twice_is_an_extra_obligation() -> None:
    result = report([obligation()], [obligation(), obligation()])
    assert result["summary"]["extra_in_candidate"] == 1
    assert "duplicate_obligation_ids" in result["blocking_reasons"]


def test_unobserved_rule_blocks_cutover() -> None:
    catalog = [{"market": "TX", "rule_id": "R1"}, {"market": "CA", "rule_id": "R1"}]
    result = report([obligation()], [obligation()], catalog)
    assert result["blocking_reasons"] == ["unobserved_rules_present"]
    assert coverage(result) == {("TX", "R1"): "tested", ("CA", "R1"): "never_observed"}


def test_candidate_output_is_not_an_observation() -> None:
    result = report([], [obligation()])
    assert coverage(result) == {("TX", "R1"): "never_observed"}
    assert "no_legacy_obligations" in result["blocking_reasons"]


def test_rule_seen_in_cases_but_not_compared_blocks_cutover() -> None:
    catalog = [{"market": "TX", "rule_id": "R1"}, {"market": "CA", "rule_id": "R2"}]
    case = observed("POL-1", "R2")
    result = report([obligation()], [obligation()], catalog, [case])
    assert coverage(result)["CA", "R2"] == "seen"
    assert result["blocking_reasons"] == [
        "uncompared_observed_cases",
        "untested_rules_present",
    ]


def test_rule_without_a_market_is_not_credited_to_several_markets() -> None:
    catalog = [{"markets": ["TX", "CA", "NY"], "rule_id": "R1"}]
    result = report([obligation()], [obligation()], catalog, [observed("POL-1", "R1")])
    assert coverage(result)["CA", "R1"] == "never_observed"
    place = {"market": "CA", "rule_id": "R1"}
    located = observed("POL-1", "R1", observed_rule_markets=[place])
    result = report([obligation()], [obligation()], catalog, [located])
    assert coverage(result)["CA", "R1"] == "seen"
    assert coverage(result)["NY", "R1"] == "never_observed"


def test_rule_outside_the_catalog_blocks_cutover() -> None:
    row = obligation(2, rule_id="R9")
    result = report([obligation(), row], [obligation(), row])
    assert result["blocking_reasons"] == ["uncatalogued_rules_present"]
    result = report([obligation()], [obligation()], cases=[observed("POL-1", "R8")])
    assert result["blocking_reasons"] == [
        "uncompared_observed_cases",
        "uncatalogued_rules_present",
    ]


def test_empty_catalog_blocks_and_all_market_matches_any() -> None:
    assert (
        "empty_rule_catalog"
        in report([obligation()], [obligation()], [])["blocking_reasons"]
    )
    result = report([obligation()], [obligation()], [{"market": "*", "rule_id": "R1"}])
    assert result["cutover_approved"] and coverage(result) == {("ALL", "R1"): "tested"}


@pytest.mark.parametrize("amount", [504.0, "50400", True, None])
def test_amounts_must_be_integers(amount: Any) -> None:
    with pytest.raises(InputError, match="amount_cents must be an integer"):
        parse_obligations([("file:1", obligation(amount_cents=amount))])


def test_catalog_rule_needs_a_market() -> None:
    with pytest.raises(InputError, match="needs a market"):
        parse_catalog({"rules": [{"rule_id": "R1"}]})


# Critical fields


@pytest.mark.parametrize(
    ("name", "old", "new", "kind"),
    [
        ("upline_chain", ["A", "B"], ["A", "C"], "relationship"),
        ("upline_chain", ["A", "B"], ["B", "A"], "relationship"),
        ("sponsor_id", "S1", "S2", "relationship"),
        ("entity_links", [{"to": "X"}], [{"to": "Y"}], "relationship"),
        ("genealogy_path", "/a/b", None, "relationship"),
        ("routing_code", "021", "026", "structural"),
        # Recognized from words in the name.
        ("upline", ["A"], ["B"], "relationship"),
        ("parent_producer_id", "A", "B", "relationship"),
        ("sponsorChain", "A", "B", "relationship"),
        ("routing_number", "021", "026", "structural"),
        ("account_id", 1, True, "structural"),
    ],
)
@pytest.mark.parametrize("inside", ["record", "metadata", "nested metadata"])
def test_relationship_change_blocks_though_amounts_agree(
    name: str, old: Any, new: Any, kind: str, inside: str
) -> None:
    def row(value: Any) -> dict[str, Any]:
        found = {} if value is None else {name: value}
        if inside == "record":
            return obligation(**found)
        return obligation(metadata=found if inside == "metadata" else {"tree": found})

    result = report([row(old)], [row(new)])
    assert result["cutover_approved"] is False
    assert result["blocking_reasons"] == [f"{kind}_mismatch_detected"]
    assert result["mismatches"][0]["reason"] == f"{kind}_mismatch"
    assert result["mismatches"][0]["delta_cents"] == 0
    assert result["details"]["field_differences"][0]["fields"] == {
        name: {"legacy": old, "candidate": new}
    }
    assert report([row(old)], [row(old)])["cutover_approved"] is True


def test_named_critical_field() -> None:
    rows = [obligation(desk="A")], [obligation(desk="B")]
    result = report(*rows)
    assert result["cutover_approved"]
    assert result["details"]["other_field_differences"] == {"desk": 1}
    assert "desk (1)" in summarize(result)
    result = report(*rows, critical=["desk"])
    assert result["blocking_reasons"] == ["structural_mismatch_detected"]
    assert "structural_mismatch (desk)" in summarize(result)
    result = report([obligation()], [obligation()], critical=["desk"])
    assert result["blocking_reasons"] == ["critical_field_never_recorded"]
    # Always compared, so naming it is harmless.
    assert report([obligation()], [obligation()], critical=["policy_id"])[
        "cutover_approved"
    ]


@pytest.mark.parametrize(
    "name", ["producer_id", "metadata.producer_id", "metadata.payee.producer_id"]
)
def test_critical_field_in_metadata_with_a_standard_name(name: str) -> None:
    def row(value: str, **changes: Any) -> dict[str, Any]:
        found: dict[str, Any] = {"producer_id": value}
        if "payee" in name:
            found = {"payee": [found]}
        return obligation(metadata=found, **changes)

    rows = [row("PRD-1")], [row("PRD-2")]
    assert report(*rows)["cutover_approved"]
    assert report(rows[0], rows[0], critical=[name])["cutover_approved"]
    label = name if "." in name else "metadata.producer_id"
    changed = {label: {"legacy": "PRD-1", "candidate": "PRD-2"}}

    result = report(*rows, critical=[name])
    assert result["blocking_reasons"] == ["structural_mismatch_detected"]
    assert result["details"]["field_differences"][0]["fields"] == changed
    assert f"structural_mismatch ({label})" in summarize(result)

    # Dropping the field from one side is a difference too.
    result = report(rows[0], [obligation()], critical=[name])
    assert result["blocking_reasons"] == ["structural_mismatch_detected"]

    # A change to the top-level field as well is reported separately.
    result = report(rows[0], [row("PRD-2", producer_id="PRD-9")], critical=[name])
    assert result["details"]["field_differences"][0]["fields"] == {
        "producer_id": {"legacy": "PRD-1", "candidate": "PRD-9"},
        **changed,
    }


def test_critical_field_paths() -> None:
    old, new = (obligation(desk={"region.code": code}) for code in "AB")
    for name in ("region.code", "desk"):
        assert not report([old], [new], critical=[name])["cutover_approved"]
    old, new = (obligation(metadata={"region": {"code": code}}) for code in "AB")
    for name in ("region.code", "metadata.region.code"):
        result = report([old], [new], critical=[name])
        assert result["blocking_reasons"] == ["structural_mismatch_detected"]
    # A path or name that no record has can't be checked, whatever it is called.
    for name in ("metadata.producer_id", "region.", "sha256", "extra"):
        result = report([old], [old], critical=[name])
        assert result["blocking_reasons"] == ["critical_field_never_recorded"]


@pytest.mark.parametrize("side", ["missing_in_candidate", "extra_in_candidate"])
@pytest.mark.parametrize("inside", ["record", "metadata"])
@pytest.mark.parametrize(
    ("name", "values"),
    [
        ("upline_chain", (["A", "B"], ["A", "C"])),
        ("sponsor_id", ("S1", "S2")),
        ("desk", ("D1", "D2")),
    ],
)
def test_missing_and_extra_records_are_kept_whole(
    side: str, inside: str, name: str, values: tuple[Any, Any]
) -> None:
    entries = []
    for value in values:
        fields = {name: value}
        row = obligation(2, **(fields if inside == "record" else {"metadata": fields}))
        files = [obligation(), row], [obligation()]
        result = report(*(files if side == "missing_in_candidate" else files[::-1]))
        assert result["details"][side] == [row]
        entries.append(result["details"][side])
    assert entries[0] != entries[1]


def referral(number: int = 1, **changes: Any) -> dict[str, Any]:
    return {
        "obligation_id": f"REF-{number}",
        "rule_id": "R1",
        "status": "accepted",
        "provider": "DR-1",
        **changes,
    }


def test_records_without_amounts() -> None:
    catalog = [{"market": "ALL", "rule_id": "R1"}]
    result = report([referral()], [referral()], catalog)
    assert result["cutover_approved"] is True
    assert result["details"]["legacy_records_without_field"]["amount_cents"] == 1
    for change, reason in (
        ({"status": "refused"}, "status_mismatch_detected"),
        ({"parent_id": "P"}, "relationship_mismatch_detected"),
        # With no amount to compare, every other field counts.
        ({"provider": "DR-2"}, "structural_mismatch_detected"),
        ({"amount_cents": 5, "currency": "USD"}, "amount_mismatch_detected"),
    ):
        result = report([referral()], [referral(**change)], catalog)
        assert reason in result["blocking_reasons"]
        assert result["mismatches"][0]["delta_cents"] is None
        assert "None" not in summarize(result)
    result = report([referral()], [referral(2)], catalog)
    assert "REF-1  ALL/R1  no amount" in summarize(result)
    with pytest.raises(InputError, match="currency is required"):
        parse_obligations([("x", referral(amount_cents=5))])


def test_several_currencies_are_not_added_together() -> None:
    legacy = [obligation(1), obligation(2, currency="JPY"), obligation(3)]
    candidate = [obligation(1), obligation(2, currency="JPY", amount_cents=50401)]
    result = report(legacy, candidate)
    assert result["details"]["net_delta_cents_by_currency"] == {
        "JPY": 1,
        "USD": -50400,
    }
    text = summarize(result)
    assert "Delta on mismatches" not in text
    assert "Net delta, JPY:       +1 " in text and "504.00 USD" in text


# Command line


def test_cli_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fields = {"state": "TX", "rule_id": "R1"}
    events = write_lines(
        tmp_path / "events.jsonl", [event(1, fields=fields, policy_id="POL-1")]
    )
    linked = str(tmp_path / "linked.json")
    assert main(["link", events, "-o", linked]) == 0
    assert main(["graph", linked, "-o", str(tmp_path / "out")]) == 0
    assert {p.name for p in (tmp_path / "out").iterdir()} == {
        "operational_graph.json",
        "operational_graph.jsonld",
        "operational_graph.graphml",
        "operational_graph.cypher",
        "workflow_library.html",
    }
    output = tmp_path / "report.json"

    assert main(compare_args(tmp_path, [obligation()])) == 0
    assert json.loads(output.read_text())["cutover_approved"] is True
    assert "CUTOVER APPROVED" in capsys.readouterr().out

    assert main(compare_args(tmp_path, [obligation(amount_cents=50399)])) == 1
    assert json.loads(output.read_text())["cutover_approved"] is False
    printed = capsys.readouterr().out
    assert (
        "CUTOVER BLOCKED" in printed
        and "OBL-1  TX/R1  -0.01  amount_mismatch" in printed
    )


def test_bad_input_replaces_an_earlier_approval(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_cases(tmp_path / "linked.json")
    output = tmp_path / "report.json"
    assert main(compare_args(tmp_path, [obligation()])) == 0
    assert main(compare_args(tmp_path, [obligation(amount_cents=504.0)])) == 2
    result = json.loads(output.read_text())
    assert result["cutover_approved"] is False
    assert result["blocking_reasons"] == ["invalid_input"]
    assert (
        "candidate.jsonl:1: amount_cents must be an integer" in capsys.readouterr().err
    )


def test_cli_does_not_overwrite_its_input(tmp_path: Path) -> None:
    path = write_lines(tmp_path / "events.jsonl", [event(1, policy_id="P")])
    before = Path(path).read_text()
    assert main(["link", path, "-o", path]) == 2
    assert Path(path).read_text() == before


def test_cli_key_and_critical_field_options(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    events = write_lines(tmp_path / "events.jsonl", [event(1, bin="B1", order_id="O")])
    linked = tmp_path / "linked.json"
    assert main(["link", events, "-o", str(linked)]) == 0
    assert "Cases are named by: order_id" in capsys.readouterr().out
    assert main(["link", events, "-o", str(linked), "--primary-key", "bin"]) == 0
    assert json.loads(linked.read_text())["cases"][0]["primary_key"] == "B1"

    legacy = write_lines(tmp_path / "old.jsonl", [obligation(desk="A")])
    args = compare_args(tmp_path, [obligation(desk="B")])
    args[args.index("--legacy") + 1] = legacy
    write_cases(linked)
    assert main(args) == 0
    assert main([*args, "--critical-field", "desk"]) == 1

    args = compare_args(tmp_path, [obligation(metadata={"producer_id": "PRD-2"})])
    write_lines(
        tmp_path / "legacy.jsonl", [obligation(metadata={"producer_id": "PRD-1"})]
    )
    assert main(args) == 0
    for name in ("producer_id", "metadata.producer_id"):
        assert main([*args, "--critical-field", name]) == 1


def test_program_name_in_help(capsys: pytest.CaptureFixture[str]) -> None:
    for options, name in (({}, "openadapt-parity"), ({"prog": "x y"}, "x y")):
        with pytest.raises(SystemExit):
            main(["link", "--help"], **options)
        assert f"usage: {name} link" in capsys.readouterr().out


# Evidence hashes


def test_row_hash_recipe() -> None:
    """Other tools repeat this recipe, so changing it breaks them."""
    text = '{"a":[1,null],"b":"\\u00e9"}'
    row = {"b": "\u00e9", "a": [1, None]}
    assert row_sha256(row) == hashlib.sha256(text.encode()).hexdigest()
    assert row_sha256(row) == (
        "fdaff1fbea8b4eb51e48128b1db50baa5f3ff6285a4d66f88d8573babc400fd4"
    )


def test_report_names_the_exact_files_and_rows(tmp_path: Path) -> None:
    write_cases(tmp_path / "linked.json")
    args = compare_args(tmp_path, [obligation()])
    assert main(args) == 0
    details = json.loads((tmp_path / "report.json").read_text())["details"]
    assert details["input_hashes"] == {
        f"{name}_sha256": hashlib.sha256((tmp_path / file).read_bytes()).hexdigest()
        for name, file in (
            ("legacy", "legacy.jsonl"),
            ("candidate", "candidate.jsonl"),
            ("catalog", "rule_catalog.json"),
            ("cases", "linked.json"),
        )
    }
    assert details["compared_hashes"] == {"OBL-1": row_sha256(obligation())}
    # A batch that pays another amount is not the row that was compared.
    assert row_sha256(obligation(amount_cents=499900)) != row_sha256(obligation())


def test_approvals_of_different_rows_differ() -> None:
    first = report([obligation()], [obligation()])
    other = obligation(amount_cents=72500)
    second = report([other], [other])
    assert first["cutover_approved"] and second["cutover_approved"]
    assert first["summary"] == second["summary"]
    assert first["details"]["compared_hashes"] != second["details"]["compared_hashes"]


def test_row_hash_covers_the_whole_candidate_row() -> None:
    changed = obligation(metadata={"period": "2027-01"}, memo="x")
    result = report([obligation()], [changed])
    assert result["cutover_approved"]
    assert result["details"]["compared_hashes"] == {"OBL-1": row_sha256(changed)}


def test_only_rows_with_one_partner_have_a_hash() -> None:
    legacy = [obligation(1), obligation(2), obligation(3), obligation(5)]
    wrong = obligation(5, amount_cents=1)
    candidate = [obligation(1), obligation(2), obligation(2), obligation(4), wrong]
    hashes = report(legacy, candidate)["details"]["compared_hashes"]
    assert hashes == {
        "OBL-1": row_sha256(obligation(1)),
        "OBL-5": row_sha256(wrong),
    }


def test_rejected_input_is_hashed_but_binds_no_rows(tmp_path: Path) -> None:
    write_cases(tmp_path / "linked.json")
    args = compare_args(tmp_path, [])
    (tmp_path / "candidate.jsonl").write_text(json.dumps(obligation()) + "\n{")
    assert main(args) == 2
    details = json.loads((tmp_path / "report.json").read_text())["details"]
    assert details["compared_hashes"] == {}
    assert details["input_hashes"]["candidate_sha256"]
    assert details["input_hashes"]["catalog_sha256"] is None


def test_numbers_out_of_range_are_rejected() -> None:
    row = json.loads('{"fee": 1e999}')
    with pytest.raises(InputError, match="a number is out of range"):
        report([obligation()], [obligation(**row)])
