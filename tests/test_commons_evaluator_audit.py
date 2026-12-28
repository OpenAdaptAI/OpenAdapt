"""Tests for scripts/commons_evaluator_audit.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from commons_evaluator_audit import audit_evaluator, main, rank_evaluators


OSWORLD_SPEEDTEST = {
    "id": "26660ad1-6ebb-4f59-8cba-a8432dfe8d38",
    "snapshot": "multiapps",
    "instruction": (
        "Please measure my network situation through speedtest.net, copy the "
        "results in speedtest.net/results, and save them to ~/Test/Speed/results.txt."
    ),
    "evaluator": {
        "func": "file_contains",
        "result": {"type": "vm_file", "path": "/home/user/Test/Speed/results.txt"},
        "expected": {"type": "rule", "rules": {"expected": ["Ping", "Download", "Upload"]}},
    },
}

OSWORLD_SSH_CHROOT = {
    "id": "5812b315-e7bd-4265-b51f-863c02174c28",
    "snapshot": "os",
    "instruction": (
        'Please create an SSH user named "charles" with password "Ex@mpleP@55w0rd!" '
        'on Ubuntu who is only allowed to access the folder "/home/test1".'
    ),
    "evaluator": {
        "func": "check_include_exclude",
        "result": {
            "type": "vm_command_line",
            "command": './check_password.sh charles && [ "$(getent passwd charles | cut -d: -f6)" = "/home/test1" ]',
        },
        "expected": {
            "type": "rule",
            "rules": {"include": ["Password, home directory, and write permission check passed"], "exclude": []},
        },
    },
}

OSWORLD_VSCODE_NUMPY = {
    "id": "7aeae0e2-70ee-4705-821d-1bba5d5b2ddd",
    "snapshot": "vscode",
    "instruction": "Please help me visualize all numpy arrays in current python file within VS Code.",
    "evaluator": {
        "func": "check_include_exclude",
        "result": {"type": "accessibility_tree"},
        "expected": {
            "type": "rule",
            "rules": {
                "include": ["VARIABLES", "X", "idx", "means", "confint"],
                "exclude": ["SyntaxError", "Traceback"],
            },
        },
    },
}

STRONG_CALC_REOPEN = {
    "id": "strong-calc-reopen-01",
    "snapshot": "libreoffice_calc",
    "instruction": "Update cell C4 to 450.00 and keep the SUM formula in C5.",
    "evaluator": {
        "func": "compare_table",
        "result": {"type": "vm_file", "path": "/home/user/budget.ods"},
        "expected": {"type": "cloud_file", "path": "gold.ods"},
        "checks_untouched_surfaces": True,
    },
}


def test_confirmed_osworld_false_passes_score_high_and_rank_at_top() -> None:
    tasks = [STRONG_CALC_REOPEN, OSWORLD_SPEEDTEST, OSWORLD_SSH_CHROOT, OSWORLD_VSCODE_NUMPY]
    ranked = rank_evaluators(tasks)

    top3_ids = {r.task_id for r in ranked[:3]}
    assert top3_ids == {
        OSWORLD_SPEEDTEST["id"],
        OSWORLD_SSH_CHROOT["id"],
        OSWORLD_VSCODE_NUMPY["id"],
    }
    assert ranked[3].task_id == STRONG_CALC_REOPEN["id"]
    assert ranked[3].risk_score == 0.0

    by_id = {r.task_id: r for r in ranked}
    assert "substring_numeric_mismatch" in by_id[OSWORLD_SPEEDTEST["id"]].gap_codes
    assert "security_restriction_unchecked" in by_id[OSWORLD_SSH_CHROOT["id"]].gap_codes
    assert "a11y_tree_missing_error_exclusions" in by_id[OSWORLD_VSCODE_NUMPY["id"]].gap_codes


def test_expected_leverage_scales_with_runs_affected() -> None:
    ranked = rank_evaluators(
        [OSWORLD_SPEEDTEST, OSWORLD_SSH_CHROOT],
        runs_by_task={
            OSWORLD_SPEEDTEST["id"]: 40,
            OSWORLD_SSH_CHROOT["id"]: 5,
        },
    )
    assert ranked[0].task_id == OSWORLD_SPEEDTEST["id"]
    assert ranked[0].expected_leverage > ranked[1].expected_leverage


def test_missing_reopen_and_untouched_surface_detection() -> None:
    weak_office = {
        "id": "calc-text-only",
        "snapshot": "libreoffice_calc",
        "instruction": "Update row 4 in budget.ods and leave every other field at its default.",
        "evaluator": {
            "func": "file_contains",
            "result": {"type": "vm_file", "path": "/home/user/budget.ods"},
            "expected": {"type": "rule", "rules": {"expected": ["Operations"]}},
        },
    }
    report = audit_evaluator(weak_office)
    assert "missing_reopen_check" in report.gap_codes
    assert "untouched_surface_blindness" in report.gap_codes


def test_cli_json_output(tmp_path: Path, capsys) -> None:
    (tmp_path / "speedtest.json").write_text(json.dumps(OSWORLD_SPEEDTEST), encoding="utf-8")
    (tmp_path / "strong.json").write_text(json.dumps(STRONG_CALC_REOPEN), encoding="utf-8")
    rc = main(["--eval-dir", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["task_id"] == OSWORLD_SPEEDTEST["id"]
    assert payload[0]["risk_score"] > 0
