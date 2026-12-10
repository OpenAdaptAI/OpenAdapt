"""openadapt-kernel's suite runs inside the required `ci` check.

ci.yml calls packages.yml, whose `kernel` job runs ruff, mypy and the kernel's
whole suite when a change touches packages/kernel. packages-gate fails the
check when that job was selected but skipped, so a kernel change can't merge
untested. The release lookup (scripts/ci/newest_green.py) reads the same job.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


PACKAGES = _load("packages.yml")
JOBS = PACKAGES["jobs"]


def _classify(changed: list[str], event: str, tmp_path: Path) -> dict[str, str]:
    step = next(
        s for s in JOBS["scope"]["steps"] if s.get("name") == "Classify the change"
    )
    diff = 'changed="$(git diff --name-only "$base" HEAD)"'
    assert diff in step["run"]
    script = step["run"].replace(diff, 'changed="$STUB_CHANGED"')
    out = tmp_path / "github_output"
    out.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "EVENT_NAME": event,
        "BEFORE_SHA": "",
        "GROUP_BASE_SHA": "",
        "STUB_CHANGED": "\n".join(changed),
        "GITHUB_OUTPUT": str(out),
    }
    result = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, cwd=ROOT
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return dict(
        line.split("=", 1) for line in out.read_text().splitlines() if "=" in line
    )


def _gate(outputs: dict[str, str], results: dict[str, str], event: str) -> int:
    step = next(
        s
        for s in JOBS["packages-gate"]["steps"]
        if s.get("name") == "Require every selected package job to pass"
    )
    script = "\n".join(step["run"].splitlines()[1:-1])
    needs = {"scope": {"result": "success", "outputs": outputs}}
    needs.update({name: {"result": result} for name, result in results.items()})
    return subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "RESULTS": json.dumps(needs), "EVENT_NAME": event},
        capture_output=True,
        text=True,
    ).returncode


def test_ci_reaches_the_kernel_job_through_packages():
    assert _load("ci.yml")["jobs"]["packages"]["uses"] == (
        "./.github/workflows/packages.yml"
    )
    job = JOBS["kernel"]
    assert job["needs"] == "scope"
    assert "needs.scope.outputs.kernel == 'true'" in job["if"]
    assert "draft != true" in job["if"]
    assert JOBS["scope"]["outputs"]["kernel"] == "${{ steps.classify.outputs.kernel }}"
    assert "kernel" in JOBS["packages-gate"]["needs"]


def test_the_kernel_job_lints_typechecks_and_runs_the_whole_suite():
    job = JOBS["kernel"]
    assert job["defaults"]["run"]["working-directory"] == "packages/kernel"
    runs = "\n".join(step.get("run", "") for step in job["steps"])
    assert "uv sync --locked" in runs
    assert "--extra browser --extra dev" in runs
    assert "playwright install chromium" in runs
    assert "ruff check src tests" in runs
    assert "mypy" in runs
    assert "pytest tests" in runs
    # Nothing narrows the suite on the PR tier.
    pytest_lines = [
        line.strip()
        for line in runs.splitlines()
        if line.strip().startswith("uv run --no-sync pytest")
    ]
    assert pytest_lines[0] == "uv run --no-sync pytest tests -q"
    # The only other run is demo synthesis, over both of its test modules, and
    # it fails when any of them is skipped or none ran.
    (demo,) = pytest_lines[1:]
    assert "../../tests/test_demo_synthesis.py" in demo
    assert "../../tests/test_demo_synthesis_e2e.py" in demo and "-rs" in demo
    # The raw-value egress check and keyed shifter regressions run here too.
    assert "../../tests/test_phi_masking_hmac.py" in demo
    assert "skipped" in runs and "--lock packages/types" in runs
    for step in job["steps"]:
        if "uses" in step:
            ref = step["uses"].split("@", 1)[1].split()[0]
            assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref)


@pytest.mark.parametrize(
    ("changed", "selected"),
    [
        (["packages/kernel/src/openadapt_kernel/runner.py"], "true"),
        (["packages/kernel/README.md"], "true"),
        (["packages/kernel/uv.lock"], "true"),
        ([".github/workflows/packages.yml"], "true"),
        (["packages/flow/openadapt_flow/ir.py"], "false"),
        (["openadapt/cli.py"], "false"),
        (["openadapt/demo_synthesis.py"], "true"),
        (["tests/test_demo_synthesis_e2e.py"], "true"),
        (["tests/test_phi_masking_hmac.py"], "true"),
        (["README.md"], "false"),
    ],
)
def test_scope_selects_the_kernel_for_kernel_changes_only(
    changed: list[str], selected: str, tmp_path: Path
):
    assert _classify(changed, "pull_request", tmp_path)["kernel"] == selected


def test_a_scheduled_run_selects_the_kernel(tmp_path: Path):
    assert _classify([], "schedule", tmp_path)["kernel"] == "true"


@pytest.mark.parametrize("event", ["pull_request", "merge_group", "push"])
@pytest.mark.parametrize(
    ("result", "code"),
    [("success", 0), ("failure", 1), ("cancelled", 1), ("skipped", 1)],
)
def test_the_gate_fails_a_selected_kernel_job_that_did_not_pass(
    event: str, result: str, code: int
):
    assert _gate({"kernel": "true"}, {"kernel": result}, event) == code


def test_the_gate_accepts_an_unselected_skipped_kernel_job():
    assert _gate({"kernel": "false"}, {"kernel": "skipped"}, "pull_request") == 0


def test_the_old_kernel_workflows_are_gone():
    assert not (WORKFLOWS / "kernel.yml").exists()
    assert not (WORKFLOWS / "kernel-ci.yml").exists()


def test_kernel_releases_read_the_packages_kernel_job():
    spec = importlib.util.spec_from_file_location(
        "newest_green", ROOT / "scripts" / "ci" / "newest_green.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    paths, workflow, prefixes = module.PACKAGES["kernel"]
    assert paths == ["packages/kernel"]
    assert workflow == "packages.yml"
    name = JOBS["kernel"]["name"]
    for python in ("3.11", "3.12"):
        rendered = name.replace("${{ matrix.python-version }}", python)
        assert any(rendered.startswith(prefix) for prefix in prefixes), rendered
