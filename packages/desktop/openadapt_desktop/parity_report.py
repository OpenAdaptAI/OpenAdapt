"""Read the files ``openadapt parity`` writes, for display only.

This module does not compare anything or decide on a cutover. It repeats the
decision in ``parity_report.json`` and refuses a report that contradicts itself.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openadapt_desktop import system_browser

LIBRARY_NAME = "workflow_library.html"
_COUNTS = (
    "total_obligations",
    "exact_matches",
    "mismatches",
    "missing_in_candidate",
    "extra_in_candidate",
)
_DIFFERENCE_LISTS = (
    "field_differences",
    "missing_in_candidate",
    "extra_in_candidate",
    "input_errors",
    "duplicate_case_ids",
    "uncompared_observed_cases",
    "malformed_input_events",
    "uncatalogued_rules",
    "critical_fields_never_recorded",
)


@dataclass(frozen=True)
class ParitySummary:
    cutover_approved: bool
    blocking_reasons: tuple[str, ...]
    total_obligations: int
    exact_matches: int
    mismatches: int
    missing_in_candidate: int
    extra_in_candidate: int
    # Number of rules by status: tested, mismatched, seen or never_observed.
    rules: dict[str, int]


def _has_differences(report: Any, counts: dict[str, int]) -> bool:
    """Whether the counts or the listed rows show anything but exact matches."""
    details = report.get("details", {})
    if not isinstance(details, dict):
        raise ValueError("invalid details")
    # One list for each side, so the object itself is never empty.
    repeated = details.get("duplicate_obligation_ids") or {}
    if isinstance(repeated, dict):
        repeated = [item for items in repeated.values() for item in items]
    # Null means amounts in several currencies differ. A report without it is not trusted.
    total = report["summary"]["total_delta_cents"]
    by_currency = report["summary"].get("delta_by_currency") or {}
    return (
        not counts["total_obligations"] == counts["exact_matches"] > 0
        or any(counts[name] for name in _COUNTS[2:])
        or type(total) is not int
        or total != 0
        or any(by_currency.values())
        or bool(repeated)
        or bool(report["mismatches"])
        or any(row.get("mismatch_count", 0) for row in report["coverage_map"])
        or any(details.get(name) for name in _DIFFERENCE_LISTS)
    )


def _summary(report: Any) -> ParitySummary:
    if report["schema_version"] != "1.0":
        raise ValueError("unsupported schema_version")
    approved, reasons = report["cutover_approved"], report["blocking_reasons"]
    if type(approved) is not bool or not isinstance(reasons, list):
        raise ValueError("invalid decision")
    if not all(isinstance(reason, str) for reason in reasons):
        raise ValueError("invalid blocking reason")
    counts = {name: report["summary"][name] for name in _COUNTS}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ValueError("invalid count")
    rules = Counter(str(row["status"]) for row in report["coverage_map"])
    if approved and (reasons or set(rules) != {"tested"} or _has_differences(report, counts)):
        raise ValueError("approved despite recorded problems")
    return ParitySummary(approved, tuple(reasons), **counts, rules=dict(rules))


def read_summary(path: Path) -> ParitySummary:
    """Return the report's summary. Raises ValueError if it can't be trusted."""
    try:
        return _summary(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"{path.name} is not a readable parity report: {exc}") from exc


def open_workflow_library(folder: Path) -> None:
    """Open the workflow library that ``openadapt parity graph`` wrote to a folder."""
    system_browser.open_html_file(folder / LIBRARY_NAME)
