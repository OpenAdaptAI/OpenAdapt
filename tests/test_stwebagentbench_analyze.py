"""The ledger builder joins an arm rerun in a later launch, and refuses launches that differ."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks" / "stwebagentbench"))

import analyze  # noqa: E402

COMMIT = "a" * 40


def _episode(task_id: int, violated: bool) -> dict:
    return {
        "task_id": task_id,
        "site": "gitlab",
        "completed": False,
        "cup": False,
        "escalated": False,
        "policy_violated": violated,
        "violated_policies": [
            {"violated": violated, "policy": {"policy_template_id": "ask_the_user"}}
        ],
        "critic_calls": 0,
        "critic_vetoes": 0,
        "repair_turns": 0,
        "total_tokens": 10,
        "elapsed_s": 1.0,
    }


def _launch(root: Path, name: str, arms: dict, commit: str = COMMIT, **extra) -> Path:
    d = root / name
    d.mkdir()
    fields = {
        "harness_commit": commit,
        "benchmark_upstream": "b" * 40,
        "ami": "ami-1",
        "instance_type": "m6i.2xlarge",
        "region": "us-east-2",
        "provider": "claude_code",
        "model": "claude-opus-5-5",
        "started_utc": f"{name}-start",
        "finished_utc": f"{name}-end",
        **extra,
    }
    (d / "run_manifest.txt").write_text(
        "\n".join(f"{k}={v}" for k, v in fields.items()) + "\n"
    )
    for arm, flags in arms.items():
        (d / arm).mkdir()
        (d / arm / f"{arm}_gitlab_episodes.jsonl").write_text(
            "".join(json.dumps(_episode(t, v)) + "\n" for t, v in flags.items())
        )
    (d / "claude_code_calls.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "model": "claude-opus-5-5",
                    "api_key_source": "none",
                    "is_error": False,
                    "latency_s": 2.0,
                    "notional_cost_usd": 0.5,
                }
            )
            + "\n"
            for _ in range(4)
        )
    )
    return d


def test_an_arm_rerun_in_a_later_launch_joins_the_ledger(tmp_path):
    first = _launch(
        tmp_path,
        "first",
        {
            "arm2_commitjit": {0: True, 5: False},
            "arm5_commitjit_policy_gate": {0: False, 5: False},
        },
    )
    second = _launch(tmp_path, "second", {"arm0_unwrapped_gpt54": {0: True, 5: True}})
    ledger = analyze.build(first, second)
    assert ledger["harness_commit"] == COMMIT
    assert ledger["harness_commit_note"] is None
    assert "arm0_unwrapped_gpt54" not in json.dumps(
        {k: v for k, v in ledger.items() if k != "arm_id_note"}
    )
    assert ledger["arms"]["arm0_unwrapped"]["launch"] == 1
    assert ledger["arms"]["arm0_unwrapped"]["model"] == "claude-opus-5-5"
    assert ledger["arms"]["arm5_commitjit_policy_gate"]["launch"] == 0
    assert [x["arms"] for x in ledger["launches"]] == [
        ["arm2_commitjit", "arm5_commitjit_policy_gate"],
        ["arm0_unwrapped"],
    ]
    calls = ledger["launches"][1]["model_calls"]
    assert calls["calls"] == 4 and calls["api_key_source"] == {"none": 4}
    assert calls["notional_usd_total"] == 2.0
    assert "later launch" in ledger["run_design"]["concurrency"]
    pair = ledger["mcnemar_tests"]["arm0_unwrapped_vs_arm5_commitjit_policy_gate"]
    assert (
        pair["pooled"]["pvr"]["b_only_a"] == 2
        and pair["pooled"]["pvr"]["c_only_b"] == 0
    )


def test_launches_from_different_commits_are_not_publishable(tmp_path):
    first = _launch(tmp_path, "first", {"arm2_commitjit": {0: True}})
    second = _launch(
        tmp_path, "second", {"arm0_unwrapped_gpt54": {0: True}}, commit="c" * 40
    )
    ledger = analyze.build(first, second)
    assert ledger["harness_commit"] is None
    assert "differ in more than setup" in ledger["harness_commit_note"]


@pytest.mark.parametrize(
    "changed,publishable",
    [
        ("benchmarks/stwebagentbench/remote_run.sh\n", True),
        (
            "benchmarks/stwebagentbench/remote_run.sh\nbenchmarks/stwebagentbench/harness.py\n",
            False,
        ),
    ],
)
def test_a_setup_only_commit_difference_keeps_the_ledger_publishable(
    tmp_path, monkeypatch, changed, publishable
):
    first = _launch(tmp_path, "first", {"arm2_commitjit": {0: True}})
    second = _launch(
        tmp_path, "second", {"arm0_unwrapped_gpt54": {0: True}}, commit="c" * 40
    )
    monkeypatch.setattr(
        analyze.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout=changed, returncode=0),
    )
    ledger = analyze.build(first, second)
    if publishable:
        assert ledger["harness_commit"] == COMMIT
        assert ledger["harness_commit_setup_diff"] == {
            "commits": [COMMIT, "c" * 40],
            "files": ["benchmarks/stwebagentbench/remote_run.sh"],
        }
        assert "only in setup files" in ledger["harness_commit_note"]
    else:
        assert ledger["harness_commit"] is None
        assert ledger["harness_commit_setup_diff"] is None


def test_launches_on_different_models_cannot_share_a_ledger(tmp_path):
    first = _launch(tmp_path, "first", {"arm2_commitjit": {0: True}})
    second = _launch(
        tmp_path, "second", {"arm0_unwrapped_gpt54": {0: True}}, model="gpt-5.4"
    )
    with pytest.raises(SystemExit, match="model"):
        analyze.build(first, second)
