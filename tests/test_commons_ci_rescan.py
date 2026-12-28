"""Tests for scripts/commons_ci_rescan.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import pytest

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


def test_ci_rescan_tuple_diff_escaping_and_baseline_requirement(tmp_path: Path) -> None:
    eval_dir = tmp_path / "evals"
    eval_dir.mkdir()
    (eval_dir / "strong.json").write_text(json.dumps(STRONG_EVAL), encoding="utf-8")

    # --fail-on-new without --baseline-json must fail fast
    with pytest.raises(SystemExit):
        main(["--eval-dir", str(eval_dir), "--fail-on-new"])

    base_json = tmp_path / "baseline.json"
    base_report = run_ci_rescan(eval_dir)
    assert base_report["checkpoint"]["algorithm"] == "unsigned"
    base_json.write_text(json.dumps(base_report), encoding="utf-8")

    # Add weak evaluator -> newly_flagged uses domain/task:gap tuple
    (eval_dir / "weak.json").write_text(json.dumps(WEAK_EVAL), encoding="utf-8")
    tiles_dir = tmp_path / "tiles"
    out_json = tmp_path / "rescan.json"
    out_md = tmp_path / "rescan.md"

    rc = main(
        [
            "--eval-dir", str(eval_dir),
            "--baseline-json", str(base_json),
            "--out-json", str(out_json),
            "--out-markdown", str(out_md),
            "--tiles-dir", str(tiles_dir),
            "--fail-on-new",
        ]
    )
    assert rc == 1
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["newly_flagged"] == [
        f"unknown/{WEAK_EVAL['id']}:substring_numeric_mismatch"
    ]
    assert (tiles_dir / "tiles" / "0" / "0.p" / "2.bin").exists()

    md = out_md.read_text(encoding="utf-8")
    assert "Unsigned Merkle root" in md
    assert render_markdown_summary(report) == md

    # Markdown injection in task_id is safely escaped
    injected = dict(WEAK_EVAL, id="bad|@everyone\n**bold**")
    (eval_dir / "weak.json").write_text(json.dumps(injected), encoding="utf-8")
    rep_inj = run_ci_rescan(eval_dir)
    md_inj = render_markdown_summary(rep_inj)
    assert "@everyone" not in md_inj
    assert "\n**bold**" not in md_inj
