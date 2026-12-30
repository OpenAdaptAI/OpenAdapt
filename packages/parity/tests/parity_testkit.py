"""Helpers shared by the test files in this folder."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from openadapt_parity import (
    compare,
    link_events,
    parse_catalog,
    parse_events,
    parse_obligations,
)

START = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)


def event(
    number: int,
    role: str = "intake_clerk",
    minutes: float = 0,
    fields: dict[str, Any] | None = None,
    session: str | None = None,
    **identifiers: str | None,
) -> dict[str, Any]:
    return {
        "event_id": f"evt_{number:05d}",
        "device_id": "vdi-01",
        "role": role,
        "user_hash": "u_1",
        "app_name": f"App-{role}",
        "session_id": session or f"sess_{number}",
        "timestamp": (START + timedelta(minutes=minutes))
        .isoformat()
        .replace("+00:00", "Z"),
        "action_type": f"act_{role}",
        "identifiers": {
            "policy_id": None,
            "producer_id": None,
            "batch_id": None,
            "case_ref": None,
            **identifiers,
        },
        "fields": fields or {},
        "screenshot_ref": None,
        "masked_fields": [],
    }


def link(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return link_events(parse_events((f"row {i}", row) for i, row in enumerate(rows)))


def write_lines(path: Path, rows: list[dict[str, Any]]) -> str:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return str(path)


def obligation(number: int = 1, **changes: Any) -> dict[str, Any]:
    return {
        "obligation_id": f"OBL-{number}",
        "policy_id": f"POL-{number}",
        "producer_id": "PRD-1",
        "market": "TX",
        "rule_id": "R1",
        "amount_cents": 50400,
        "currency": "USD",
        "status": "approved",
        "metadata": {"period": "2026-12"},
        **changes,
    }


def observed(
    key: str = "POL-1", *rules: str, name: str | None = None, **details: Any
) -> dict[str, Any]:
    """A linked case. ``name`` is the identifier field that names it."""
    named = {} if name is None else {"primary_key_name": name}
    return {
        "case_id": f"CASE-{key}",
        "primary_key": key,
        "observed_rules": list(rules),
        "details": {**named, **details},
    }


def cases_of(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One case for each policy, or for each record that has none."""
    rules: dict[str, dict[str, None]] = {}
    for row in rows:
        key = row.get("policy_id", row["obligation_id"])
        rules.setdefault(key, {})[row["rule_id"]] = None
    return [observed(key, *found) for key, found in rules.items()]


def report(
    legacy: list[dict[str, Any]],
    candidate: list[dict[str, Any]],
    catalog: Any = ({"market": "TX", "rule_id": "R1"},),
    cases: list[dict[str, Any]] | None = None,
    critical: Sequence[str] = (),
) -> dict[str, Any]:
    result = compare(
        parse_obligations(("legacy", row) for row in legacy),
        parse_obligations(("candidate", row) for row in candidate),
        parse_catalog(list(catalog)),
        {"cases": cases_of(legacy) if cases is None else cases},
        critical,
    )
    summary = result["summary"]
    assert summary["total_obligations"] == (
        summary["exact_matches"]
        + summary["mismatches"]
        + summary["missing_in_candidate"]
        + summary["extra_in_candidate"]
    )
    assert len(result["mismatches"]) == summary["mismatches"]
    assert result["cutover_approved"] == (not result["blocking_reasons"])
    return result


def write_cases(path: Path, *cases: dict[str, Any], **changes: Any) -> None:
    document = {"cases": cases or [observed("POL-1", "R1")], **changes}
    path.write_text(json.dumps(document))


def compare_args(folder: Path, candidate: list[dict[str, Any]]) -> list[str]:
    catalog = folder / "rule_catalog.json"
    catalog.write_text(json.dumps({"rules": [{"market": "TX", "rule_id": "R1"}]}))
    return [
        "compare",
        "--legacy",
        write_lines(folder / "legacy.jsonl", [obligation()]),
        "--candidate",
        write_lines(folder / "candidate.jsonl", candidate),
        "--catalog",
        str(catalog),
        "--cases",
        str(folder / "linked.json"),
        "-o",
        str(folder / "report.json"),
    ]
