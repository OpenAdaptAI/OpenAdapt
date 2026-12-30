"""The parity report is shown as written, or not at all."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from openadapt_desktop import parity_report, system_browser


def report(**changes: Any) -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "cutover_approved": True,
        "blocking_reasons": [],
        "summary": {
            "total_obligations": 2,
            "exact_matches": 2,
            "mismatches": 0,
            "missing_in_candidate": 0,
            "extra_in_candidate": 0,
            "total_delta_cents": 0,
        },
        "coverage_map": [{"market": "TX", "rule_id": "R1", "status": "tested"}],
        "mismatches": [],
        **changes,
    }


def read(folder: Path, value: Any) -> parity_report.ParitySummary:
    path = folder / "parity_report.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return parity_report.read_summary(path)


def test_summary_repeats_the_decision(tmp_path):
    summary = read(tmp_path, report())
    assert summary.cutover_approved and summary.exact_matches == 2
    blocked = read(
        tmp_path, report(cutover_approved=False, blocking_reasons=["unobserved_rules_present"])
    )
    assert not blocked.cutover_approved
    assert blocked.blocking_reasons == ("unobserved_rules_present",)
    assert blocked.rules == {"tested": 1}


@pytest.mark.parametrize(
    "value",
    [
        [],
        {},
        report(schema_version="2.0"),
        report(cutover_approved=1),
        report(cutover_approved="true"),
        report(blocking_reasons=["amount_mismatch_detected"]),
        report(coverage_map=[]),
        report(coverage_map=[{"status": "never_observed"}]),
        report(summary={**report()["summary"], "exact_matches": 1}),
        report(summary={**report()["summary"], "mismatches": "0"}),
        # Approved, but the report's own numbers or rows say otherwise.
        report(summary={**report()["summary"], "mismatches": 1}),
        report(summary={**report()["summary"], "missing_in_candidate": 1}),
        report(summary={**report()["summary"], "extra_in_candidate": 1}),
        report(summary={**report()["summary"], "total_obligations": 0, "exact_matches": 0}),
        report(
            coverage_map=[
                {"rule_id": "R1", "status": "tested"},
                {"rule_id": "R2", "status": "never_observed"},
            ]
        ),
        report(coverage_map=[{"status": "tested", "mismatch_count": 1}]),
        report(mismatches=[{"obligation_id": "OBL-1"}]),
        report(details={"field_differences": [{"obligation_id": "OBL-1"}]}),
        report(details={"missing_in_candidate": [{"obligation_id": "OBL-1"}]}),
        report(details={"extra_in_candidate": [{"obligation_id": "OBL-1"}]}),
        report(details=[]),
        report(details={"duplicate_obligation_ids": {"legacy": ["OBL-1"], "candidate": []}}),
        report(details={"duplicate_obligation_ids": {"legacy": [], "candidate": ["OBL-1"]}}),
        report(details={"duplicate_obligation_ids": ["OBL-1"]}),
        report(details={"duplicate_case_ids": ["CASE-1"]}),
        report(details={"uncompared_observed_cases": [{"case_id": "CASE-1"}]}),
        report(details={"malformed_input_events": 1}),
        report(details={"uncatalogued_rules": [{"market": "TX", "rule_id": "R1"}]}),
        report(details={"critical_fields_never_recorded": ["desk"]}),
        report(summary={**report()["summary"], "total_delta_cents": 1}),
        report(summary={**report()["summary"], "total_delta_cents": -1}),
        report(summary={**report()["summary"], "total_delta_cents": None}),
        report(summary={k: v for k, v in report()["summary"].items() if "delta" not in k}),
        report(summary={**report()["summary"], "delta_by_currency": {"JPY": -1, "USD": 1}}),
    ],
)
def test_a_report_that_cannot_be_trusted_is_refused(tmp_path, value):
    with pytest.raises(ValueError, match="parity_report.json is not a readable"):
        read(tmp_path, value)


def test_an_approval_with_empty_details_is_shown(tmp_path):
    """These are the details that ``openadapt-parity`` writes with an approval."""
    details = {
        "field_differences": [],
        "missing_in_candidate": [],
        "extra_in_candidate": [],
        "duplicate_obligation_ids": {"legacy": [], "candidate": []},
        "uncatalogued_rules": [],
        "critical_fields_never_recorded": [],
        "flagged_ambiguous_events": 72,
        "malformed_input_events": 0,
        "duplicate_case_ids": [],
        "uncompared_observed_cases": [],
        "input_errors": [],
    }
    summary = {**report()["summary"], "delta_by_currency": {}}
    assert read(tmp_path, report(details=details, summary=summary)).cutover_approved


def test_a_blocked_report_with_differences_is_shown(tmp_path):
    summary = read(
        tmp_path,
        report(
            cutover_approved=False,
            blocking_reasons=["amount_mismatch_detected"],
            summary={**report()["summary"], "exact_matches": 1, "mismatches": 1},
            mismatches=[{"obligation_id": "OBL-1"}],
        ),
    )
    assert not summary.cutover_approved and summary.mismatches == 1


def test_a_missing_report_is_refused(tmp_path):
    with pytest.raises(ValueError):
        parity_report.read_summary(tmp_path / "parity_report.json")


def test_library_opens_with_the_system_handler(tmp_path, monkeypatch):
    launched = []
    monkeypatch.setattr(system_browser, "_launch", launched.append)
    with pytest.raises(RuntimeError):
        parity_report.open_workflow_library(tmp_path)
    page = tmp_path / "workflow_library.html"
    page.write_text("<html></html>")
    parity_report.open_workflow_library(tmp_path)
    assert launched == [str(page.resolve())]


def test_only_html_files_open(tmp_path, monkeypatch):
    monkeypatch.setattr(system_browser, "_launch", lambda target: pytest.fail(target))
    script = tmp_path / "library.command"
    script.write_text("echo")
    with pytest.raises(RuntimeError):
        system_browser.open_html_file(script)
    if sys.platform != "win32":
        # The file a link leads to is what would open.
        link = tmp_path / "workflow_library.html"
        link.symlink_to(script)
        with pytest.raises(RuntimeError):
            system_browser.open_html_file(link)
