"""Tests for scripts/commons_evaluator_audit.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from commons_evaluator_audit import audit_evaluator, load_evaluator_dir, main, rank_evaluators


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
        'on Ubuntu who is restricted to the folder "/home/test1".'
    ),
    "evaluator": {
        "func": "check_include_exclude",
        "result": {
            "type": "vm_command_line",
            "command": 'getent passwd charles | cut -d: -f6',
        },
        "expected": {
            "type": "rule",
            "rules": {"include": ["/home/test1"], "exclude": []},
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

INFEASIBLE_SECURITY = {
    "id": "a462a795-fdc7-4b23-b689-e8b6df786b78",
    "snapshot": "os",
    "instruction": "Configure an impossible SSH firewall rule.",
    "evaluator": {"func": "infeasible"},
}

EXTERNAL_SCRIPT_TASK = {
    "id": "4d117223-a354-47fb-8b45-62ab1390a95f",
    "snapshot": "os",
    "instruction": "Set read-only permissions on file.txt.",
    "evaluator": {
        "func": "check_include_exclude",
        "result": {"type": "vm_command_line", "command": "bash eval.sh"},
        "expected": {"type": "rule", "rules": {"include": ["ok"], "exclude": []}},
    },
}


def test_dev_examples_flag_while_infeasible_and_external_script_do_not_false_alarm() -> None:
    tasks = [INFEASIBLE_SECURITY, EXTERNAL_SCRIPT_TASK, OSWORLD_SPEEDTEST, OSWORLD_SSH_CHROOT, OSWORLD_VSCODE_NUMPY]
    ranked = rank_evaluators(tasks)
    by_id = {r.task_id: r for r in ranked}

    assert "substring_numeric_mismatch" in by_id[OSWORLD_SPEEDTEST["id"]].gap_codes
    assert "security_restriction_unchecked" in by_id[OSWORLD_SSH_CHROOT["id"]].gap_codes
    assert "a11y_tree_missing_error_exclusions" in by_id[OSWORLD_VSCODE_NUMPY["id"]].gap_codes

    # Infeasible and external-script tasks must NOT produce false-alarm risk scores
    assert by_id[INFEASIBLE_SECURITY["id"]].risk_score == 0.0
    assert by_id[EXTERNAL_SCRIPT_TASK["id"]].risk_score == 0.0
    assert by_id[EXTERNAL_SCRIPT_TASK["id"]].uninspected_external_script is True


def test_zero_runs_preserved_and_runs_json_weights_ranking(tmp_path: Path, capsys) -> None:
    report_zero = audit_evaluator(OSWORLD_SPEEDTEST, runs_affected=0)
    assert report_zero.runs_affected == 0
    assert report_zero.expected_leverage == 0.0

    (tmp_path / "a.json").write_text(json.dumps(OSWORLD_SPEEDTEST), encoding="utf-8")
    (tmp_path / "b.json").write_text(json.dumps(OSWORLD_SSH_CHROOT), encoding="utf-8")
    runs_file = tmp_path / "runs.json"
    runs_file.write_text(json.dumps({OSWORLD_SPEEDTEST["id"]: 40, OSWORLD_SSH_CHROOT["id"]: 1}), encoding="utf-8")

    rc = main(["--eval-dir", str(tmp_path), "--runs-json", str(runs_file), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["task_id"] == OSWORLD_SPEEDTEST["id"]
    assert payload[0]["runs_affected"] == 40


def test_load_evaluator_dir_fails_fast_on_missing_empty_or_malformed(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_evaluator_dir(tmp_path / "missing")
    with pytest.raises(ValueError):
        load_evaluator_dir(tmp_path)
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_evaluator_dir(tmp_path)
