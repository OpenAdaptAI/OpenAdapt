"""Tests for scripts/commons_ci_rescan.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from commons_ci_rescan import main, render_markdown_summary, run_ci_rescan


WEAK_EVAL = {
    "id": "26660ad1-6ebb-4f59-8cba-a8432dfe8d38",
    "snapshot": "multiapps",
    "instruction": "Measure my network speed through speedtest.net and save to results.txt.",
    "evaluator": {
        "func": "file_contains",
        "result": {"type": "vm_file", "path": "/home/user/Test/Speed/results.txt"},
        "expected": {"type": "rule", "rules": {"expected": ["Ping", "Download", "Upload"]}},
    },
}

STRONG_EVAL = {
    "id": "strong-01",
    "snapshot": "libreoffice_calc",
    "instruction": "Update cell C4 to 450.00.",
    "evaluator": {
        "func": "compare_table",
        "result": {"type": "vm_file", "path": "/home/user/budget.ods"},
        "checks_untouched_surfaces": True,
    },
}


def test_ci_rescan_emits_merkle_checkpoint_tiles_and_diff(tmp_path: Path) -> None:
    eval_dir = tmp_path / "evals"
    eval_dir.mkdir()
    (eval_dir / "strong.json").write_text(json.dumps(STRONG_EVAL), encoding="utf-8")

    # Baseline with zero flagged evaluators
    base_json = tmp_path / "baseline.json"
    base_report = run_ci_rescan(eval_dir)
    assert base_report["flagged_count"] == 0
    base_json.write_text(json.dumps(base_report), encoding="utf-8")

    # Add weak evaluator -> newly_flagged catches it and --fail-on-new exits 1
    (eval_dir / "weak.json").write_text(json.dumps(WEAK_EVAL), encoding="utf-8")
    tiles_dir = tmp_path / "tiles"
    out_json = tmp_path / "rescan.json"
    out_md = tmp_path / "rescan.md"

    rc = main(
        [
            "--eval-dir",
            str(eval_dir),
            "--baseline-json",
            str(base_json),
            "--out-json",
            str(out_json),
            "--out-markdown",
            str(out_md),
            "--tiles-dir",
            str(tiles_dir),
            "--fail-on-new",
        ]
    )
    assert rc == 1
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["flagged_count"] == 1
    assert report["newly_flagged"] == [WEAK_EVAL["id"]]
    assert len(report["checkpoint"]["root_hash"]) == 64
    assert (tiles_dir / "tiles" / "0" / "0.bin").exists()

    md = out_md.read_text(encoding="utf-8")
    assert "Grade-the-Grader CI Rescan" in md
    assert WEAK_EVAL["id"] in md
    assert render_markdown_summary(report) == md
