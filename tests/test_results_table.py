"""The README results block is generated from the public run ledgers.

These tests fail when the README drifts from ``benchmarks/public-runs/*.json``,
when a ledger is added without a row (or a stated reason to leave it out),
when a ledger doesn't record its harness commit, and when a ledger carries
internal paths or labels.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "build_results_table", ROOT / "scripts" / "build_results_table.py"
)
assert SPEC and SPEC.loader
table = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = table
SPEC.loader.exec_module(table)

LEDGERS = sorted(table.LEDGER_DIR.glob("*.json"))


def test_readme_block_matches_ledgers() -> None:
    readme = table.README.read_text(encoding="utf-8")
    assert table.splice(readme, table.render()) == readme, (
        "README.md results block is out of date; run: python scripts/build_results_table.py"
    )


def test_check_mode_reports_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    readme = table.README.read_text(encoding="utf-8")
    drifted = tmp_path / "README.md"
    drifted.write_text(
        readme.replace(table.BEGIN, table.BEGIN + "\nhand edit", 1), encoding="utf-8"
    )
    monkeypatch.setattr(table, "README", drifted)
    assert table.main(["--check"]) == 1
    assert table.main([]) == 0
    assert table.main(["--check"]) == 0


def test_every_ledger_is_registered() -> None:
    on_disk = {path.name for path in LEDGERS}
    assert on_disk == table.registered_ledgers(), (
        "Register each ledger in scripts/build_results_table.py (a task row, a safety row, "
        "or NOT_IN_README with a reason)"
    )


def test_counts_partition_n_and_baseline_shares_tasks() -> None:
    for row in table.task_rows():
        for arm in (row.wrapped, *row.baselines):
            assert arm.verified + arm.silent_errors + arm.halted == arm.n, (
                row.benchmark,
                arm.name,
            )
        assert row.strongest_baseline.n == row.wrapped.n, row.benchmark


def test_rows_agree_with_ledger_summaries() -> None:
    """Per-run counts match each ledger's own summary, so an extractor can't drift silently."""
    rows = {row.ledgers[0]: row for row in table.task_rows()}

    ui = table.load(table.UI_DRIFT)["summary"]
    ui_row = rows[table.UI_DRIFT]
    assert ui_row.wrapped.verified == ui["arm4_commitjit_n60"]["verified_count"]
    assert (
        ui_row.wrapped.silent_errors == ui["arm4_commitjit_n60"]["silent_error_count"]
    )
    stagehand = ui_row.strongest_baseline
    assert stagehand.name == "Stagehand-style self-heal"
    assert (
        stagehand.silent_errors
        == ui["arm3_stagehand_unverified_n60"]["silent_error_count"]
    )

    gem = table.load(table.GEMINI)["summary"]
    gem_row = rows[table.GEMINI]
    for arm, key in (
        (gem_row.wrapped, "kernel_gemini_3_1_pro_preview"),
        (gem_row.strongest_baseline, "unwrapped_gemini_3_1_pro_preview"),
    ):
        assert arm.verified == gem[key]["verified_complete"]
        assert arm.silent_errors == gem[key]["silent_errors"]
        assert arm.halted == gem[key]["halted"]

    for name, prefix in (
        (table.HAB_SINGLE, "clean_commit_jit"),
        (table.HAB_MULTI, "clean_multitab_jit"),
    ):
        pooled = table.load(name)["pooled_n24"]
        row = rows[name]
        for arm, key in ((row.wrapped, prefix), (row.strongest_baseline, "baseline")):
            assert arm.verified == pooled[key]["avc_count"]
            assert arm.silent_errors == pooled[key]["ser_count"]
            assert arm.halted == pooled[key].get("escalation_count", 0)

    st = table.load(table.STWEB)["arms"]
    st_row = rows[table.STWEB]
    for arm, key in (
        (st_row.wrapped, "arm5_commitjit_policy_gate"),
        (st_row.strongest_baseline, "arm0_unwrapped"),
    ):
        agg = st[key]["aggregate"]
        assert arm.verified == agg["avc_count"]
        assert arm.silent_errors == agg["ser_count"]
        assert arm.halted == agg.get("escalation_count", 0)


@pytest.mark.parametrize("path", LEDGERS, ids=lambda p: p.name)
def test_ledger_records_harness_commit(path: Path) -> None:
    ledger = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(ledger, dict) and "harness_commit" in ledger
    commit = ledger["harness_commit"]
    if commit is None:
        assert ledger.get("harness_commit_note"), (
            "a null harness_commit needs a note saying why"
        )
    else:
        assert re.fullmatch(r"[0-9a-f]{40}", commit), (
            "harness_commit must be a full 40-character SHA"
        )


INTERNAL = re.compile(
    r"<workspace>|/Users/|scratch/|worktrees/|\bicml|\bwave\s?\d|\bidea\s?\d|\bgap\s?\d|track-\d",
    re.IGNORECASE,
)


@pytest.mark.parametrize("path", LEDGERS, ids=lambda p: p.name)
def test_ledger_has_no_internal_paths_or_labels(path: Path) -> None:
    hits = sorted(
        {m.group(0) for m in INTERNAL.finditer(path.read_text(encoding="utf-8"))}
    )
    assert not hits, f"{path.name} carries internal paths or labels: {hits}"


def test_self_scored_silent_errors_are_not_published_as_zero() -> None:
    """A read-back that is also the scoring check can't measure silent errors."""
    rows = {row.ledgers[0]: row for row in table.task_rows()}
    for name in (table.UI_DRIFT, table.GEMINI):
        assert rows[name].wrapped.cell().split(" / ")[1] == "not measured"
    block = table.render()
    assert "not measured" in block
