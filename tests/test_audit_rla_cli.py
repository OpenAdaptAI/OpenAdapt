"""Tests for ``evaluate_audit_verdicts`` and ``openadapt audit status``."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
from click.testing import CliRunner

from openadapt.audit_sample import (
    AuditSampleError,
    evaluate_audit_verdicts,
    load_audit_verdicts,
)
from openadapt.cli import main as cli_main

SUMMARY_KEYS = set(
    "schema mode n_commits n_sampled n_resolved n_flagged n_pending obs_lower"
    " obs_upper true_lower true_upper halted certified alarmed next_sample_rate".split()
)


def _rows(verdicts: list) -> list[dict]:
    return [{"commit_id": f"c{i}", "verdict": v} for i, v in enumerate(verdicts)]


def _write_jsonl(path: Path, rows: list) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def test_clean_stream_certifies() -> None:
    rows = _rows(["clean"] * 150) + [{"commit_id": "u1", "sampled": False}]
    summary = evaluate_audit_verdicts(rows)
    assert summary["mode"] == "CERTIFIED_AUTO"
    assert summary["certified"] and not summary["halted"]
    assert summary["next_sample_rate"] == 0.05
    assert summary["true_upper"] < 0.05
    assert summary["n_commits"] == 151 and summary["n_sampled"] == 150


def test_high_error_stream_halts() -> None:
    verdicts = ["flagged" if i % 3 == 0 else "clean" for i in range(60)]
    summary = evaluate_audit_verdicts(_rows(verdicts))
    assert summary["mode"] == "HALTED_REQUALIFY"
    assert summary["halted"] and not summary["certified"]
    assert summary["next_sample_rate"] == 1.0
    assert summary["n_flagged"] == 20


def test_pending_reviews_do_not_stall_certification() -> None:
    summary = evaluate_audit_verdicts(_rows(["clean"] * 150 + [None] * 10))
    assert summary["certified"]
    assert summary["n_pending"] == 10 and summary["n_resolved"] == 150
    # Scattered pending reviews count as flags and block certification.
    verdicts = [None if i % 10 == 0 else "clean" for i in range(200)]
    summary = evaluate_audit_verdicts(_rows(verdicts))
    assert summary["mode"] == "PROBATION" and not summary["certified"]


@pytest.mark.parametrize("pending_every", [0, 7])
def test_shuffled_review_order_matches_in_order(pending_every: int) -> None:
    verdicts = [
        None
        if pending_every and i % pending_every == 0
        else ("flagged" if i % 9 == 0 else "clean")
        for i in range(120)
    ]
    rows = _rows(verdicts)
    order = list(range(len(rows)))
    random.Random(7).shuffle(order)
    shuffled = [
        {**r, "reviewed_at": f"2026-12-01T{order[i] // 60:02d}:{order[i] % 60:02d}Z"}
        for i, r in enumerate(rows)
    ]
    expected = evaluate_audit_verdicts(rows)
    actual = evaluate_audit_verdicts(shuffled)
    if pending_every:
        for key in ("mode", "halted", "certified", "alarmed", "n_pending"):
            assert actual[key] == expected[key]
    else:
        assert actual == expected


def test_audit_sample_manifest_rows_are_accepted(tmp_path: Path) -> None:
    samples = [
        {"run_id": f"r{i}", "spot_check": {"verdict": "pass", "reviewed_at": None}}
        for i in range(150)
    ]
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({"schema": "audit_sample_v1", "samples": samples}))
    summary = evaluate_audit_verdicts(load_audit_verdicts(path))
    assert summary["certified"] and summary["n_resolved"] == 150


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([{"commit_id": "a"}, {"commit_id": "a"}], "row 2: duplicate commit_id"),
        ([{"verdict": "clean"}], "commit_id or run_id"),
        ([{"commit_id": "a", "verdict": "maybe"}], "verdict must be"),
        ([{"commit_id": "a", "sampled": "yes"}], "sampled must be"),
        ([{"commit_id": "a", "verdict": "clean", "reviewed_at": "soon"}], "ISO"),
        (["not an object"], "JSON object"),
        ([{"commit_id": "u", "sampled": False, "verdict": "ok"}], "not sampled"),
    ],
)
def test_bad_rows_rejected(rows: list, message: str) -> None:
    with pytest.raises(AuditSampleError, match=message):
        evaluate_audit_verdicts(rows)


def test_cli_status_json_schema_and_table(tmp_path: Path) -> None:
    path = _write_jsonl(tmp_path / "v.jsonl", _rows(["clean"] * 150))
    runner = CliRunner()
    result = runner.invoke(cli_main, ["audit", "status", str(path), "--json"])
    assert result.exit_code == 0, result.output
    summary = json.loads(result.output)
    assert set(summary) == SUMMARY_KEYS
    assert summary["schema"] == "audit_status_v1"
    assert summary["mode"] == "CERTIFIED_AUTO"
    table = runner.invoke(cli_main, ["audit", "status", str(path)])
    assert table.exit_code == 0
    assert "Mode: CERTIFIED_AUTO" in table.output


@pytest.mark.parametrize(
    "flag",
    [
        ["--alpha-max", "0"],
        ["--alpha-max", "1.5"],
        ["--delta", "nan"],
        ["--arl", "1"],
        ["--sample-rate", "0"],
        ["--sample-rate", "1.1"],
    ],
)
def test_cli_status_rejects_bad_flags(tmp_path: Path, flag: list[str]) -> None:
    path = _write_jsonl(tmp_path / "v.jsonl", _rows(["clean"]))
    result = CliRunner().invoke(cli_main, ["audit", "status", str(path), *flag])
    assert result.exit_code == 2
    assert flag[0] in result.output


def test_cli_status_rejects_bad_files(tmp_path: Path) -> None:
    runner = CliRunner()
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"commit_id": "a"}\n{not json\n', encoding="utf-8")
    dup = _write_jsonl(tmp_path / "dup.jsonl", [{"commit_id": "a"}] * 2)
    for path, message in (
        (bad, "line 2: malformed JSON"),
        (dup, "duplicate commit_id"),
        (tmp_path / "missing.jsonl", "not found"),
    ):
        result = runner.invoke(cli_main, ["audit", "status", str(path)])
        assert result.exit_code == 1
        assert message in result.output
