"""Tests for ``evaluate_audit_verdicts`` and ``openadapt audit status``."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
from click.testing import CliRunner

from openadapt.audit_sample import AuditSampleError, evaluate_audit_verdicts
from openadapt.cli import main as cli_main

SUMMARY_KEYS = set(
    "schema mode n_commits n_sampled n_resolved n_flagged n_pending obs_lower obs_upper"
    " true_lower true_upper consistent halted certified alarmed next_sample_rate".split()
)


def _row(commit_id: str, verdict=None, rate=1.0, sampled=True, **extra) -> dict:
    row = {"commit_id": commit_id, "sample_rate": rate, "sampled": sampled}
    return {**row, "verdict": verdict, **extra}


def _rows(verdicts: list) -> list[dict]:
    return [_row(f"c{i}", v) for i, v in enumerate(verdicts)]


def _write_jsonl(path: Path, rows: list) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def test_clean_stream_certifies() -> None:
    rows = [_row(f"c{i}", "clean", rate=0.5, sampled=True) for i in range(150)] + [
        _row("u1", rate=0.5, sampled=False)
    ]
    summary = evaluate_audit_verdicts(rows)
    assert summary["mode"] == "CERTIFIED_AUTO"
    assert summary["certified"] and not summary["halted"]
    assert summary["next_sample_rate"] == 0.05
    assert summary["true_upper"] < 0.05
    assert summary["n_commits"] == 151 and summary["n_sampled"] == 150


def test_varying_sample_rates_cannot_certify_and_still_alarm() -> None:
    # Codex counterexample: 150 clean at rate=1.0 + 150 unsampled at rate=1e-9
    rows = [_row(f"c{i}", "clean", rate=1.0, sampled=True) for i in range(150)] + [
        _row(f"u{i}", None, rate=1e-9, sampled=False) for i in range(150)
    ]
    summary = evaluate_audit_verdicts(rows)
    assert summary["mode"] == "PROBATION"
    assert not summary["certified"] and not summary["halted"]
    assert summary["obs_lower"] == 0.0 and summary["obs_upper"] == 1.0
    assert summary["true_lower"] == 0.0 and summary["true_upper"] == 1.0
    assert summary["n_commits"] == 300 and summary["n_sampled"] == 150
    # A flagged low-rate commit still triggers the HT alarm.
    rows_alarm = rows + [_row("f0", "flagged", rate=0.05, sampled=True)]
    alarm_summary = evaluate_audit_verdicts(rows_alarm, arl=100.0)
    assert alarm_summary["alarmed"] and alarm_summary["mode"] == "HALTED_REQUALIFY"


def test_high_error_stream_halts() -> None:
    verdicts = ["flagged" if i % 3 == 0 else "clean" for i in range(60)]
    summary = evaluate_audit_verdicts(_rows(verdicts))
    assert summary["mode"] == "HALTED_REQUALIFY"
    assert summary["halted"] and not summary["certified"]
    assert summary["next_sample_rate"] == 1.0
    assert summary["n_flagged"] == 20
    summary = evaluate_audit_verdicts(_rows(["clean"] * 150 + ["flagged"] * 30))
    assert summary["halted"] and not summary["consistent"]


def test_pending_reviews_do_not_stall_certification() -> None:
    summary = evaluate_audit_verdicts(_rows([None] + ["clean"] * 150 + [None] * 100))
    assert summary["certified"] and summary["obs_upper"] < 0.06
    assert summary["n_pending"] == 101 and summary["n_resolved"] == 150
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


def test_regression_alarm_weights_by_sample_rate() -> None:
    rows = [_row("c0", "flagged", rate=0.05)]
    summary = evaluate_audit_verdicts(rows, arl=100.0)
    assert summary["alarmed"] and not summary["halted"]
    assert summary["mode"] == "HALTED_REQUALIFY"


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([_row("a"), _row("a")], "row 2: duplicate commit_id"),
        ([{"verdict": "clean"}], "non-empty commit_id"),
        ([_row("a", "maybe")], "verdict must be"),
        ([_row("a", sampled="yes")], "sampled must be"),
        ([_row("a", rate=True)], "sample_rate must be"),
        ([{"commit_id": "a", "sampled": True}], "sample_rate must be"),
        ([_row("a", "clean", reviewed_at="soon")], "ISO"),
        ([_row("a", "clean", reviewed_at="0001-01-01T00:00:00+01:00")], "ISO"),
        (["not an object"], "JSON object"),
        ([_row("u", "ok", rate=0.5, sampled=False)], "not sampled"),
        ([_row("u", None, rate=1.0, sampled=False)], "sample_rate 1.0 must be sampled"),
        ([{"schema": "audit_sample_v1", "run_id": "r"}], "fixed-size draw"),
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
    bad.write_text(json.dumps(_row("a")) + "\n{not json\n", encoding="utf-8")
    dup = _write_jsonl(tmp_path / "dup.jsonl", [_row("a")] * 2)
    twice = tmp_path / "twice.jsonl"
    twice.write_text('{"commit_id": "a", "commit_id": "b"}\n', encoding="utf-8")
    binary = tmp_path / "binary.jsonl"
    binary.write_bytes(b"\xff\xfe")
    nan_extra = tmp_path / "nan_extra.jsonl"
    nan_extra.write_text(
        '{"commit_id": "a", "sample_rate": 1.0, "sampled": true, "verdict": "clean", "extra": NaN}\n',
        encoding="utf-8",
    )
    deep = tmp_path / "deep.jsonl"
    deep.write_text(
        '{"commit_id": "a", "sample_rate": 1.0, "sampled": true, "extra": '
        + "[" * 20000
        + "]" * 20000
        + "}\n",
        encoding="utf-8",
    )
    for path, message in (
        (bad, "line 2: malformed JSON"),
        (dup, "duplicate commit_id"),
        (twice, "duplicate key"),
        (nan_extra, "malformed JSON"),
        (deep, "malformed JSON"),
        (binary, "cannot read"),
        (tmp_path / "missing.jsonl", "cannot read"),
    ):
        result = runner.invoke(cli_main, ["audit", "status", str(path)])
        assert result.exit_code == 1
        assert message in result.output
