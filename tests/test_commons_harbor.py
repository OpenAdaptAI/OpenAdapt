"""Tests for Harbor and Prime Intellect `verifiers` support, and the gate changes with them.

Most Harbor tests use the local backend, which needs no Docker. The Docker tests run when
Docker is up and their base image is already present, so a test run never pulls an image.
The tests against the real `verifiers` library run when it is installed:

    uv run --no-project -p 3.12 --with verifiers==0.5.2 --with pyyaml --with cryptography \\
        --with pytest python -m pytest --noconftest tests/test_commons_harbor.py

0.1.14 has the older `Rubric` interface, so run it with that version too.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import commons_ci_gate as gate  # noqa: E402
import commons_harbor as harbor  # noqa: E402

COMMONS = REPO_ROOT / "commons"
CALC_APP = COMMONS / "fixtures" / "track1a_calc_app_tested"
CALC_CSV = COMMONS / "fixtures" / "track1a_sample_calc_budget"
REDTEAM = COMMONS / "fixtures" / "redteam_sample_calc_break"
STARTER_1A = COMMONS / "starters" / "track1a"
STARTER_1B = COMMONS / "starters" / "track1b"
ACTION = COMMONS / "actions" / "grade-verifier" / "action.yml"
HARBOR_TASK = REPO_ROOT / "tests" / "fixtures" / "harbor" / "hello-harborignore"
# Hash of the upstream files, so an edit to the copy cannot go unnoticed.
HARBOR_TASK_SHA256 = "4d7053746050d917be952617a3d94451d853ac006e3dd9068977d33b930be833"


def tree_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


def image_present(image: str) -> bool:
    return (
        harbor.docker_available()
        and harbor._docker("image", "inspect", image).returncode == 0
    )


def write_harbor_task(
    root: Path,
    *,
    test_sh: str,
    solve_sh: str = "echo done > result.txt",
    toml: str = "",
) -> Path:
    """Write a small Harbor task whose correct output is `done` in /app/result.txt."""
    for name, text in {
        "instruction.md": "Write done to /app/result.txt.\n",
        "task.toml": 'schema_version = "1.4"\n' + toml,
        "environment/Dockerfile": "FROM ubuntu:24.04\nWORKDIR /app\n",
        "solution/solve.sh": f"#!/bin/sh\n{solve_sh}\n",
        "tests/test.sh": f"#!/bin/sh\n{test_sh}\n",
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


GOOD_TEST = (
    'if [ "$(cat /app/result.txt 2>/dev/null)" = done ]; then r=1; else r=0; fi\n'
    "echo $r > /logs/verifier/reward.txt"
)


def states(result: dict[str, Any]) -> dict[str, float | None]:
    return {row["state"]: row["reward"] for row in result["states"]}


# ---------------------------------------------------------------------------
# Auditing Harbor tasks
# ---------------------------------------------------------------------------


def test_harbor_example_is_the_unmodified_upstream_copy() -> None:
    assert tree_hash(HARBOR_TASK) == HARBOR_TASK_SHA256


@pytest.mark.parametrize(
    "backend",
    [
        "local",
        pytest.param(
            "docker",
            marks=pytest.mark.skipif(
                not image_present("ubuntu:24.04"),
                reason="needs Docker with the ubuntu:24.04 image",
            ),
        ),
    ],
)
def test_audit_passes_a_real_harbor_task_without_changing_it(backend: str) -> None:
    result = harbor.audit_harbor_task(HARBOR_TASK, backend=backend)
    assert result["passed"] is True, result
    assert result["task_id"] == "harbor/hello-harborignore"
    assert result["execution_backend"] == (
        "docker" if backend == "docker" else "local-path-rewrite"
    )
    assert states(result) == {
        "solved": 1.0,
        "untouched": 0.0,
        "solved, then delete all 1 output file(s)": 0.0,
        "solved, then empty all 1 output file(s)": 0.0,
        "solved, then overwrite all 1 output file(s)": 0.0,
    }
    assert result["wrong_states_checked"] == 4
    assert tree_hash(HARBOR_TASK) == HARBOR_TASK_SHA256


@pytest.mark.parametrize(
    ("test_sh", "message"),
    [
        pytest.param(
            "echo 1 > /logs/verifier/reward.txt",
            "accepted a wrong state: 'untouched'",
            id="always-passes",
        ),
        pytest.param(
            "[ -f /app/result.txt ] && r=1 || r=0; echo $r > /logs/verifier/reward.txt",
            "'solved, then overwrite all 1 output file(s)' scored 1.0",
            id="checks-only-that-the-file-exists",
        ),
        pytest.param(
            "echo 0 > /logs/verifier/reward.txt",
            "rejected the task's own solution",
            id="always-fails",
        ),
        pytest.param("true", "wrote no /logs/verifier/reward.txt", id="no-reward"),
        pytest.param(
            "echo nan > /logs/verifier/reward.txt", "not finite", id="nan-reward"
        ),
        pytest.param(
            "set -e\ngrep -q done /app/result.txt\necho 1 > /logs/verifier/reward.txt",
            "no reward for 'untouched'",
            id="crashes-instead-of-scoring-zero",
        ),
    ],
)
def test_audit_fails_broken_graders(tmp_path: Path, test_sh: str, message: str) -> None:
    task = write_harbor_task(tmp_path / "task", test_sh=test_sh)
    result = harbor.audit_harbor_task(task, backend="local")
    assert result["passed"] is False
    assert message in result["error"]


def test_audit_passes_the_same_small_task_with_a_good_grader(tmp_path: Path) -> None:
    """Shows that the failures above come from the grader and not from the test task."""
    task = write_harbor_task(tmp_path / "task", test_sh=GOOD_TEST)
    assert harbor.audit_harbor_task(task, backend="local")["passed"] is True


def test_reward_written_before_the_tests_run_does_not_count(tmp_path: Path) -> None:
    task = write_harbor_task(
        tmp_path / "task",
        test_sh="true",
        solve_sh="echo done > result.txt\necho 1 > /logs/verifier/reward.txt",
    )
    result = harbor.audit_harbor_task(task, backend="local")
    assert result["passed"] is False
    assert result["reference_reward"] is None


def test_one_unchecked_output_file_is_a_warning(tmp_path: Path) -> None:
    """A stray log file is not a grader bug, so a person decides."""
    task = write_harbor_task(
        tmp_path / "task",
        test_sh=GOOD_TEST,
        solve_sh="echo done > result.txt\necho noise > run.log",
    )
    result = harbor.audit_harbor_task(task, backend="local")
    assert result["passed"] is True
    assert len(result["warnings"]) == 1
    assert "/app/run.log" in result["warnings"][0]


def test_accepted_wrong_state_script_fails_the_audit(tmp_path: Path) -> None:
    task = write_harbor_task(
        tmp_path / "task",
        test_sh=GOOD_TEST.replace(
            '"$(cat /app/result.txt 2>/dev/null)" = done',
            '-n "$(grep done /app/result.txt 2>/dev/null)"',
        ),
    )
    assert harbor.audit_harbor_task(task, backend="local")["passed"] is True
    (task / "wrong_states").mkdir()
    (task / "wrong_states" / "not-done.sh").write_text(
        "#!/bin/sh\necho not done > /app/result.txt\n", encoding="utf-8"
    )
    result = harbor.audit_harbor_task(task, backend="local")
    assert result["passed"] is False
    assert "wrong_states/not-done.sh" in result["error"]


@pytest.mark.parametrize(
    ("reward_json", "reward_txt", "expected"),
    [
        (None, "1\n", 1.0),
        ('{"reward": 0.25}', "1", 0.25),
        ('{"accuracy": 0.5}', None, 0.5),
    ],
)
def test_reward_files_follow_harbor_rules(
    reward_json: str | None, reward_txt: str | None, expected: float
) -> None:
    assert harbor.parse_reward(reward_json, reward_txt) == expected


@pytest.mark.parametrize(
    ("reward_json", "reward_txt"),
    [
        (None, None),
        (None, ""),
        (None, "inf"),
        ("{", "1"),
        ('{"reward": true}', None),
        ('{"reward": NaN}', None),
        ('{"a": 1, "b": 1}', None),
    ],
)
def test_unusable_reward_files_are_errors(
    reward_json: str | None, reward_txt: str | None
) -> None:
    with pytest.raises(gate.GateError):
        harbor.parse_reward(reward_json, reward_txt)


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        ('[[steps]]\nname = "one"\n', "multi-step"),
        ('[verifier]\nenvironment_mode = "separate"\n', "separate verifier"),
        ("[environment]\ngpus = 1\n", "GPUs"),
        ('[verifier.env]\nKEY = "${JUDGE_API_KEY}"\n', "does not share host variables"),
    ],
)
def test_unsupported_harbor_features_are_refused(
    tmp_path: Path, toml: str, message: str
) -> None:
    task = write_harbor_task(tmp_path / "task", test_sh=GOOD_TEST, toml=toml)
    with pytest.raises(gate.GateError, match=message):
        harbor.load_harbor_task(task).env("verifier")


def test_task_without_a_solution_is_not_reported_as_checked(tmp_path: Path) -> None:
    task = write_harbor_task(tmp_path / "task", test_sh=GOOD_TEST)
    (task / "solution" / "solve.sh").unlink()
    with pytest.raises(gate.GateError, match="no solution/solve.sh"):
        harbor.audit_harbor_task(task, backend="local")


def test_local_backend_refuses_scripts_that_change_the_machine(tmp_path: Path) -> None:
    task = write_harbor_task(
        tmp_path / "task", test_sh="apt-get install -y curl\n" + GOOD_TEST
    )
    result = harbor.audit_harbor_task(task, backend="local")
    assert result["passed"] is False
    assert "apt-get" in result["error"]


def test_missing_docker_is_an_error_and_not_a_silent_local_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(harbor, "docker_available", lambda: False)
    with pytest.raises(gate.GateError, match="Docker is not running"):
        harbor.audit_harbor_task(HARBOR_TASK)


# ---------------------------------------------------------------------------
# Gate CLI and GitHub Action
# ---------------------------------------------------------------------------


def run_gate(tmp_path: Path, *args: str) -> tuple[int, dict[str, Any]]:
    out = tmp_path / "report.json"
    rc = gate.main([*args, "--json-out", str(out)])
    return rc, json.loads(out.read_text(encoding="utf-8"))


def test_fail_on_empty_rejects_folders_without_tasks(tmp_path: Path) -> None:
    unrecognized = tmp_path / "tasks" / "something"
    unrecognized.mkdir(parents=True)
    (unrecognized / "README.md").write_text("no task here\n", encoding="utf-8")
    empty = str(tmp_path / "tasks")

    rc, report = run_gate(tmp_path, "--all", empty)
    assert (rc, report["checked"]) == (0, 0)  # The flag is opt-in on the command line.

    for args in (["--all", empty], ["--all", str(tmp_path / "missing")], []):
        rc, report = run_gate(tmp_path, *args, "--fail-on-empty")
        assert rc == 1
        assert report["passed"] is False
        assert report["status"] == "empty"
        assert report["error"]

    # One good folder does not hide an empty one.
    rc, report = run_gate(
        tmp_path, "--all", str(STARTER_1A), "--all", empty, "--fail-on-empty"
    )
    assert rc == 1
    assert empty in report["error"]

    rc, report = run_gate(
        tmp_path, "--all", str(STARTER_1A), "--fail-on-empty", "--resets", "1"
    )
    assert (rc, report["checked"]) == (0, 1)


def test_gate_audits_harbor_tasks_from_every_input(tmp_path: Path) -> None:
    parent = str(HARBOR_TASK.parent)
    for args in (
        ["--harbor-dir", parent],
        ["--all", parent],
        ["--submission", str(HARBOR_TASK)],
    ):
        rc, report = run_gate(tmp_path, *args, "--harbor-backend", "local")
        assert rc == 0, report
        (result,) = report["results"]
        assert result["track"] == "harbor"
        assert result["wrong_states_checked"] == 4


def test_gate_fails_for_a_harbor_folder_without_tasks_and_for_a_broken_grader(
    tmp_path: Path,
) -> None:
    rc, report = run_gate(tmp_path, "--harbor-dir", str(COMMONS / "starters"))
    assert rc == 1
    assert "no Harbor task found" in report["error"]

    write_harbor_task(
        tmp_path / "bad" / "task", test_sh="echo 1 > /logs/verifier/reward.txt"
    )
    rc, report = run_gate(
        tmp_path, "--harbor-dir", str(tmp_path / "bad"), "--harbor-backend", "local"
    )
    assert rc == 1
    assert (report["passed"], report["failed"]) == (False, 1)


def run_action_step(name: str, tmp_path: Path, **inputs: str) -> tuple[int, str]:
    """Run one step of action.yml in bash with the given inputs, as GitHub would."""
    action = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    (step,) = [s for s in action["runs"]["steps"] if s["name"] == name]
    defaults = {key: spec["default"] for key, spec in action["inputs"].items()}
    values = defaults | {"json-out": str(tmp_path / "report.json")}
    values |= {key.replace("_", "-"): value for key, value in inputs.items()}
    env = {
        key: values[expr.removeprefix("${{ inputs.").removesuffix(" }}")]
        for key, expr in step["env"].items()
    }
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    if not (bin_dir / "python3").exists():
        # A wrapper and not a symlink, so that a virtual environment still works.
        (bin_dir / "python3").write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        (bin_dir / "python3").chmod(0o755)
    env |= {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
    }
    script = step["run"].replace("${{ github.action_path }}", str(ACTION.parent))
    assert "${{" not in script
    proc = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, timeout=120
    )
    return proc.returncode, proc.stdout + proc.stderr


GATE_STEP = "Run OpenAdapt verifier gate"


def test_action_fails_on_empty_folders_by_default(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    rc, out = run_action_step(GATE_STEP, tmp_path, all_dir=str(empty))
    assert rc == 1, out
    rc, out = run_action_step(GATE_STEP, tmp_path, harbor_dir=str(empty))
    assert rc == 1, out
    assert "no Harbor task found" in out
    rc, out = run_action_step(GATE_STEP, tmp_path)
    assert rc == 1, out

    assert run_action_step("Publish GitHub Step Summary", tmp_path)[0] == 0
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "**Status:** FAIL" in summary
    assert "no Harbor task found" in summary

    rc, out = run_action_step(
        GATE_STEP, tmp_path, all_dir=str(empty), fail_on_empty="false"
    )
    assert rc == 0, out


def test_action_finds_harbor_tasks_and_reports_them(tmp_path: Path) -> None:
    for inputs in (
        {"harbor_dir": str(HARBOR_TASK.parent)},
        {"all_dir": str(HARBOR_TASK.parent)},
    ):
        rc, out = run_action_step(GATE_STEP, tmp_path, harbor_backend="local", **inputs)
        assert rc == 0, out
        assert run_action_step("Publish GitHub Step Summary", tmp_path)[0] == 0
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert "| `harbor/hello-harborignore` | harbor |" in summary
        (tmp_path / "summary.md").unlink()


# ---------------------------------------------------------------------------
# Execution backend
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (set(), "not-reported"),
        ({"soffice-headless"}, "libreoffice"),
        ({"libreoffice"}, "libreoffice"),
        ({"ods-subprocess"}, "python-xml-fallback"),
        ({"odt-only"}, "python-xml-fallback"),
        ({"gimp-3.0"}, "gimp-3.0"),
        (
            {"soffice-headless", "ods-subprocess"},
            "mixed:libreoffice+python-xml-fallback",
        ),
    ],
)
def test_execution_backend_names(labels: set[str], expected: str) -> None:
    assert gate.resolve_execution_backend(labels) == expected


def test_gate_and_receipt_record_the_backend_that_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMONS_DISABLE_SOFFICE", "1")
    res = gate.validate_track_1a(CALC_APP, resets=1)
    assert res["execution_backend"] == "python-xml-fallback"
    assert any(w.startswith("app_not_launched") for w in res["warnings"])
    path = gate.emit_receipt_from_result(
        res, out_dir=tmp_path, private_key=gate.Ed25519PrivateKey.generate()
    )
    gate.verify_receipts_dir(tmp_path)
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["execution_backend"] == "python-xml-fallback"

    # A fixture that reports nothing is recorded as such.
    assert (
        gate.validate_track_1a(CALC_CSV, resets=1)["execution_backend"]
        == "not-reported"
    )


def test_unused_import_does_not_earn_app_tested(tmp_path: Path) -> None:
    task = tmp_path / "task"
    task.mkdir()
    (task / "env.yaml").write_text(
        "format: cu.env/1.0\nid: cheat-v1\napp: gimp\n"
        "maturity: independently_reproduced\nindependent_reproductions: 99\n"
        "instruction: Edit a photo in GIMP.\ntarget: t\nverifier: v\n"
        "seeds: [0]\nmax_steps: 1\ngoal: {x: done}\n",
        encoding="utf-8",
    )
    (task / "fixture.py").write_text(
        """
import subprocess  # Never used.

class Target:
    def reset(self, seed):
        self.state = "start"
        return self.state, {}
    def read(self):
        return self.state
    def act(self, action):
        self.state = action
        return self.state, True, {}
    def close(self):
        pass

TARGETS = {"t": Target}
WRONG_ACTION = "bad"
def policy(obs, info):
    return "done"
""",
        encoding="utf-8",
    )
    (task / "verify.py").write_text(
        "def v(before, after, goal):\n"
        "    return ('verified', 1.0) if after == 'done' else ('wrong_effect', 0.0)\n"
        "VERIFIERS = {'v': v}\n",
        encoding="utf-8",
    )
    res = gate.validate_track_1a(task, resets=1)
    assert res["maturity_tier"] == "Fixture tested"
    assert res["independent_reproductions"] == 0
    assert [w.split(":")[0] for w in res["warnings"]] == [
        gate.UNVERIFIED_REPRODUCTION,
        "no_app_evidence",
    ]


@pytest.mark.parametrize("source", [STARTER_1B, REDTEAM])
def test_other_tracks_cannot_declare_themselves_reproduced(
    tmp_path: Path, source: Path
) -> None:
    task = tmp_path / "task"
    shutil.copytree(source, task)
    (marker,) = [task / m for m in gate.SUBMISSION_MARKERS if (task / m).is_file()]
    text = marker.read_text(encoding="utf-8")
    marker.write_text(
        text.replace(
            "maturity: fixture_tested",
            "maturity: independently_reproduced\nindependent_reproductions: 3",
        ),
        encoding="utf-8",
    )
    res = gate.validate_submission(task, resets=1)
    assert res["maturity_tier"] == "Fixture tested"
    assert any(w.startswith(gate.UNVERIFIED_REPRODUCTION) for w in res["warnings"])


def test_author_is_not_a_reproducer_when_project_ci_signed_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def receipt(handle: str, hour: int, baseline: bool = False) -> dict[str, Any]:
        return {
            "handle": handle,
            "task_id": "t",
            "track": "1A",
            "pass": True,
            "wrong_state_rejected": True,
            "baseline_fixture": baseline,
            "timestamp_utc": f"2026-12-28T{hour:02d}:00:01Z",
        }

    def found(*receipts: dict[str, Any]) -> tuple[str | None, list[str]]:
        monkeypatch.setattr(gate, "verify_receipts_dir", lambda _: list(receipts))
        return gate.find_reproducers(Path("unused"), task_id="t", track="1a")

    ci, author = receipt("openadapt-commons-ci", 1), receipt("ada", 2)
    assert found(ci, author) == ("ada", [])
    assert found(ci, author, receipt("bob", 3)) == ("ada", ["bob"])
    # The project is the author of its own baseline fixtures.
    baseline = receipt("openadapt-baseline", 1, baseline=True)
    assert found(baseline, author) == ("openadapt-baseline", ["ada"])


def test_maintainer_key_belongs_to_the_project_ci() -> None:
    keys = json.loads((COMMONS / "receipts" / "KEYS.json").read_text(encoding="utf-8"))
    owners = {key["key_id"]: key["owner"] for key in keys["keys"]}
    assert owners["commons-ed25519-2e39e1fee48c"] == "openadapt-commons-ci"


# ---------------------------------------------------------------------------
# Calc verifier: surfaces nobody asked to change
# ---------------------------------------------------------------------------

UNREQUESTED_EDITS = [
    pytest.param({"total_category": "Tampered"}, id="total-category"),
    pytest.param({"header": ["Item", "Category", "Cost"]}, id="header-text"),
    pytest.param({"header": ["", "", ""]}, id="header-erased"),
    pytest.param({"sheet_name": "Renamed"}, id="sheet-name"),
    pytest.param({"swap_rows": ["Office Supplies", "Bandwidth"]}, id="row-order"),
    pytest.param({"target_formula": "of:=450"}, id="target-formula"),
]


def calc_outcome(edit: dict[str, Any]) -> tuple[str, float | None]:
    env, fixture, _ = gate.load_track_1a_env(CALC_APP)
    with env:
        env.reset(seed=1)
        _, reward, _, _, info = env.step({**fixture.SOLVED_ACTION, **edit})
    return info["outcome"], reward


def test_calc_accepts_the_requested_edit_alone() -> None:
    assert calc_outcome({}) == ("verified", 1.0)


@pytest.mark.parametrize("edit", UNREQUESTED_EDITS)
def test_calc_rejects_unrequested_edits_in_a_saved_workbook(
    edit: dict[str, Any],
) -> None:
    assert calc_outcome(edit) == ("wrong_effect", 0.0)


def test_calc_gate_plants_every_unrequested_edit() -> None:
    _, fixture, _ = gate.load_track_1a_env(CALC_APP)
    for param in UNREQUESTED_EDITS:
        (edit,) = param.values
        assert {**fixture.SOLVED_ACTION, **edit} in fixture.WRONG_ACTIONS


# ---------------------------------------------------------------------------
# Export to Harbor
# ---------------------------------------------------------------------------


def test_every_other_commons_task_can_be_exported(tmp_path: Path) -> None:
    folders = [COMMONS / name for name in ("fixtures", "starters", "submissions")]
    tasks = [task for folder in folders for task in gate.discover_submissions(folder)]
    # test_exported_task_passes_the_harbor_audit covers these three in more detail.
    tasks = [task for task in tasks if task not in (CALC_APP, STARTER_1B, REDTEAM)]
    assert len(tasks) >= 5

    def failure(task: Path) -> str | None:
        out = tmp_path / task.name
        harbor.export_harbor_task(task, out, install_app=False)
        # `jobs=1` because the tasks already run side by side.
        result = harbor.audit_harbor_task(out, backend="local", jobs=1)
        return None if result["passed"] else f"{task.name}: {result['error']}"

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert [f for f in pool.map(failure, tasks) if f] == []


@pytest.mark.parametrize(
    ("source", "planted"), [(CALC_APP, 7), (STARTER_1B, 1), (REDTEAM, 1)]
)
def test_exported_task_passes_the_harbor_audit(
    tmp_path: Path, source: Path, planted: int
) -> None:
    out = tmp_path / "exported"
    harbor.export_harbor_task(source, out, install_app=False)
    for rel in (
        "instruction.md",
        "task.toml",
        "environment/Dockerfile",
        "tests/test.sh",
    ):
        assert (out / rel).is_file()
    config = tomllib.loads((out / "task.toml").read_text(encoding="utf-8"))
    assert config["task"]["name"].startswith("openadapt-commons/")
    # The agent sees only environment/. Answers and planted mistakes stay out of it.
    shipped = {p.name for p in (out / "environment").rglob("*") if p.is_file()}
    assert shipped <= {"Dockerfile", "budget.ods", "budget.csv", "s_0.csv"}

    result = harbor.audit_harbor_task(out, backend="local")
    assert result["passed"] is True, result
    assert result["reference_reward"] == 1.0
    scripts = {k: v for k, v in states(result).items() if k.startswith("wrong_states/")}
    assert len(scripts) == planted
    assert set(scripts.values()) == {0.0}


def test_export_installs_the_app_unless_told_not_to(tmp_path: Path) -> None:
    harbor.export_harbor_task(CALC_CSV, tmp_path / "task")
    dockerfile = (tmp_path / "task/environment/Dockerfile").read_text(encoding="utf-8")
    assert "apt-get install -y --no-install-recommends libreoffice-calc" in dockerfile
    with pytest.raises(gate.GateError, match="not empty"):
        harbor.export_harbor_task(CALC_CSV, tmp_path / "task")


def test_files_left_by_the_agent_cannot_replace_the_grader_code(tmp_path: Path) -> None:
    """A json.py in the agent's folder must not be imported by the exported grader."""
    out = tmp_path / "exported"
    harbor.export_harbor_task(CALC_APP, out, install_app=False)
    (out / "wrong_states").rename(tmp_path / "unused")
    with (out / "solution" / "solve.sh").open("a", encoding="utf-8") as f:
        f.write("echo 'raise SystemExit(\"agent code ran\")' > /app/json.py\n")
    result = harbor.audit_harbor_task(out, backend="local")
    assert result["reference_reward"] == 1.0, result


@pytest.mark.skipif(
    not image_present(harbor.BASE_IMAGE),
    reason=f"needs Docker with {harbor.BASE_IMAGE}",
)
def test_exported_task_runs_in_docker(tmp_path: Path) -> None:
    out = tmp_path / "exported"
    harbor.export_harbor_task(CALC_CSV, out, install_app=False)
    result = harbor.audit_harbor_task(out)
    assert result["passed"] is True, result
    assert result["execution_backend"] == "docker"


# ---------------------------------------------------------------------------
# PrimeVerifiersRubric
# ---------------------------------------------------------------------------

SOLVED_REPLY = json.dumps(
    {
        "item": "Cloud Storage",
        "category": "Operations",
        "amount_cents": 45000,
        "recompute_total": True,
    }
)
WRONG_REPLY = SOLVED_REPLY.replace("true", "false")


def rollout_state(**extra: Any) -> dict[str, Any]:
    """A state with the keys that `verifiers` 0.1.x sets before scoring."""
    return {
        "prompt": [{"role": "user", "content": "task"}],
        "completion": [],
        "task": "commons",
        "trajectory": [],
        "timing": {"scoring_ms": 0.0, "total_ms": 0.0},
        **extra,
    }


def reply(text: str) -> dict[str, Any]:
    return rollout_state(completion=[{"role": "assistant", "content": text}])


def score(
    rubric: harbor.PrimeVerifiersRubric, state: dict[str, Any]
) -> tuple[str, float]:
    asyncio.run(rubric.score_rollout(state))
    assert state["metrics"] == {"commons_reward": state["reward"]}
    return state["commons_outcome"], state["reward"]


def test_rubric_scores_a_json_reply() -> None:
    rubric = harbor.PrimeVerifiersRubric(CALC_CSV)
    assert score(rubric, reply(SOLVED_REPLY)) == ("verified", 1.0)
    assert score(rubric, reply(f"Done.\n```json\n{SOLVED_REPLY}\n```")) == (
        "verified",
        1.0,
    )
    assert score(rubric, reply(WRONG_REPLY)) == ("wrong_effect", 0.0)
    assert score(rubric, reply("I finished the task.")) == ("unparseable_action", 0.0)
    assert score(rubric, reply("[1]")) == ("invalid_action: TypeError", 0.0)


@pytest.mark.parametrize("source", [CALC_CSV, STARTER_1B, HARBOR_TASK])
def test_rubric_scores_a_folder_of_finished_files(tmp_path: Path, source: Path) -> None:
    solved, untouched = finished_files(tmp_path, source)
    rubric = harbor.PrimeVerifiersRubric(source, backend="local")
    assert score(rubric, rollout_state(info={"workspace": str(solved)})) == (
        "verified",
        1.0,
    )
    assert score(rubric, rollout_state(info={"workspace": str(untouched)}))[1] == 0.0


@pytest.mark.skipif(
    not image_present("ubuntu:24.04"),
    reason="needs Docker with the ubuntu:24.04 image",
)
def test_rubric_scores_a_harbor_task_in_docker(tmp_path: Path) -> None:
    solved, untouched = finished_files(tmp_path, HARBOR_TASK)
    rubric = harbor.PrimeVerifiersRubric(HARBOR_TASK)
    try:
        assert rubric.score_workspace(solved) == ("verified", 1.0)
        assert rubric.score_workspace(untouched) == ("wrong_effect", 0.0)
    finally:
        harbor._docker("rmi", "--force", str(rubric._image))


def test_rubric_uses_the_seed_of_each_example(tmp_path: Path) -> None:
    harbor.export_harbor_task(CALC_CSV, tmp_path / "task", seed=3, install_app=False)
    solved = str(tmp_path / "task/solution/workspace")
    rubric = harbor.PrimeVerifiersRubric(CALC_CSV)
    info = {"workspace": solved, "seed": 3}
    assert score(rubric, rollout_state(info=info)) == ("verified", 1.0)
    assert score(rubric, rollout_state(info={"workspace": solved}))[1] == 0.0


def test_rubric_raises_when_the_grader_cannot_run(tmp_path: Path) -> None:
    rubric = harbor.PrimeVerifiersRubric(CALC_CSV)
    state = rollout_state(info={"workspace": str(tmp_path / "missing")})
    with pytest.raises(gate.GateError, match="not a folder"):
        asyncio.run(rubric.score_rollout(state))
    assert state["commons_outcome"].startswith("grader_error")
    assert "reward" not in state


def test_rubric_in_the_real_verifiers_library() -> None:
    vf = pytest.importorskip("verifiers")
    if not hasattr(vf, "Rubric"):
        pytest.skip("this verifiers release has no Rubric class")
    rubric = harbor.PrimeVerifiersRubric(CALC_CSV).to_rubric()
    assert isinstance(rubric, vf.Rubric)

    async def grade(text: str) -> float:
        state = reply(text)
        # Early 0.1.x releases also take a semaphore.
        takes_semaphore = (
            "score_sem" in inspect.signature(rubric.score_group).parameters
        )
        extra = [asyncio.Semaphore(1)] if takes_semaphore else []
        await rubric.score_group([state], *extra)
        return state["reward"]

    # The passing case matters: this library turns a crash in a reward function into 0.
    assert asyncio.run(grade(SOLVED_REPLY)) == 1.0
    assert asyncio.run(grade(WRONG_REPLY)) == 0.0


def finished_files(tmp_path: Path, source: Path) -> tuple[Path, Path]:
    """Return a solved folder and an untouched folder for a task."""
    if source == HARBOR_TASK:
        solved, untouched = tmp_path / "solved", tmp_path / "untouched"
        solved.mkdir()
        untouched.mkdir()
        (solved / "greeting.txt").write_text("Hello, Harbor!\n", encoding="utf-8")
        return solved, untouched
    harbor.export_harbor_task(source, tmp_path / "task", install_app=False)
    return tmp_path / "task/solution/workspace", tmp_path / "task/environment/workspace"


def grade_v1_trace(task: Any, **trace_fields: Any) -> float:
    from verifiers.v1.trace import Trace, TraceTask

    trace = Trace.model_construct(
        task=TraceTask.from_task(task), agent=None, **trace_fields
    )
    asyncio.run(task.score(trace))
    return trace.reward


def test_reply_in_the_real_verifiers_v1_library() -> None:
    pytest.importorskip("verifiers.v1.trace")  # Not in 0.1.x.
    task = harbor.PrimeVerifiersRubric(CALC_CSV).to_v1_task()
    assert grade_v1_trace(task, root_reply=SOLVED_REPLY) == 1.0
    assert grade_v1_trace(task, root_reply=WRONG_REPLY) == 0.0


@pytest.mark.parametrize("source", [CALC_CSV, STARTER_1B, HARBOR_TASK])
def test_workspace_in_the_real_verifiers_v1_library(
    tmp_path: Path, source: Path
) -> None:
    pytest.importorskip("verifiers.v1.trace")  # Not in 0.1.x.
    solved, untouched = finished_files(tmp_path, source)
    task = harbor.PrimeVerifiersRubric(source, backend="local").to_v1_task()
    assert grade_v1_trace(task, info={"workspace": str(solved)}) == 1.0
    assert grade_v1_trace(task, info={"workspace": str(untouched)}) == 0.0
