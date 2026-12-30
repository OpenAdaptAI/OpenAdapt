"""Every package releases from its newest green run on main.

scripts/ci/newest_green.py finds the newest first-parent commit on main that
changed the package and requires that commit's latest successful push run,
with the package's own jobs run and passed. desktop-release.yml set the rule;
the package, program-graph and launcher release workflows run the script.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
REPO = "OpenAdaptAI/OpenAdapt"


def _script():
    spec = importlib.util.spec_from_file_location(
        "newest_green", ROOT / "scripts" / "ci" / "newest_green.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


NG = _script()


def _run(**overrides) -> dict:
    run = {
        "id": 1,
        "head_sha": "a" * 40,
        "event": "push",
        "head_branch": "main",
        "conclusion": "success",
        "updated_at": "2026-10-28T10:00:00Z",
        "repository": {"full_name": REPO},
    }
    return {**run, **overrides}


def test_the_newest_successful_push_run_on_main_wins() -> None:
    sha = "a" * 40
    runs = [
        _run(id=1),
        _run(id=2, updated_at="2026-10-28T12:00:00Z"),
        _run(id=3, conclusion="cancelled", updated_at="2026-10-28T13:00:00Z"),
        _run(id=4, event="workflow_dispatch", updated_at="2026-10-28T14:00:00Z"),
        _run(id=5, head_branch="feature", updated_at="2026-10-28T15:00:00Z"),
        _run(
            id=6,
            repository={"full_name": "fork/OpenAdapt"},
            updated_at="2026-10-28T16:00:00Z",
        ),
        _run(id=7, head_sha="b" * 40, updated_at="2026-10-28T17:00:00Z"),
    ]
    assert NG.select_run(runs, sha, REPO)["id"] == 2


def test_a_cancelled_only_commit_has_no_green_run() -> None:
    # The Desktop 0.23.0 case: the commit's only push run was cancelled.
    assert NG.select_run([_run(conclusion="cancelled")], "a" * 40, REPO) is None


def test_a_green_run_must_have_run_and_passed_the_package_jobs() -> None:
    prefixes = ["flow core lint", "flow core unit"]
    ok = [
        {"name": "flow core lint (ruff, mypy)", "conclusion": "success"},
        {"name": "flow core unit (shard 1/2)", "conclusion": "success"},
        {"name": "flow core unit (shard 2/2)", "conclusion": "success"},
    ]
    assert NG.job_problems(ok, prefixes) == []
    skipped = [{**job, "conclusion": "skipped"} for job in ok]
    assert len(NG.job_problems(skipped, prefixes)) == 2
    one_failed = [*ok[:2], {**ok[2], "conclusion": "failure"}]
    assert NG.job_problems(one_failed, prefixes) == [
        "'flow core unit (shard 2/2)' ended failure"
    ]


def test_the_subject_is_the_newest_first_parent_commit_that_changed_the_package(
    tmp_path: Path,
) -> None:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (tmp_path / "packages" / "flow").mkdir(parents=True)
    (tmp_path / "packages" / "flow" / "a.py").write_text("1")
    git("add", "-A")
    git("commit", "-qm", "flow")
    flow = git("rev-parse", "HEAD")
    # A merged branch: its inner commit touches flow, the merge is the subject.
    git("checkout", "-qb", "feature")
    (tmp_path / "packages" / "flow" / "a.py").write_text("2")
    git("commit", "-qam", "inner")
    git("checkout", "-q", "main")
    git("merge", "-q", "--no-ff", "-m", "merge", "feature")
    merge = git("rev-parse", "HEAD")
    (tmp_path / "README.md").write_text("x")
    git("add", "-A")
    git("commit", "-qm", "docs")

    import os

    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        assert NG.subject("HEAD", ["packages/flow"]) == merge
        assert NG.subject("HEAD", ["packages/types"]) is None
        assert NG.subject(flow, ["packages/flow"]) == flow
    finally:
        os.chdir(cwd)


@pytest.mark.parametrize(
    "workflow, package",
    [
        ("release-program-graph.yml", "program-graph"),
        ("release-and-publish.yml", "launcher"),
    ],
)
def test_every_release_workflow_runs_the_rule_before_it_builds(
    workflow: str, package: str
) -> None:
    payload = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    for job in payload["jobs"].values():
        runs = [step.get("run") or "" for step in job.get("steps", [])]
        if any("newest_green.py" in run for run in runs):
            break
    else:
        pytest.fail(f"{workflow} never runs newest_green.py")
    assert job["permissions"]["actions"] == "read"
    gate = next(i for i, run in enumerate(runs) if "newest_green.py" in run)
    assert f"newest_green.py {package}" in runs[gate]
    # It runs before anything is built or published in that job.
    assert not any("build" in run and "python -m build" in run for run in runs[:gate])
    checkout = next(
        step for step in job["steps"] if "actions/checkout" in step.get("uses", "")
    )
    assert checkout["with"]["fetch-depth"] == 0


def test_every_released_package_has_a_rule() -> None:
    choices = yaml.safe_load((WORKFLOWS / "release-package.yml").read_text())[True][
        "workflow_dispatch"
    ]["inputs"]["package"]["options"]
    assert set(choices) - {"all"} <= set(NG.PACKAGES)
    assert {"desktop", "launcher", "program-graph"} <= set(NG.PACKAGES)


def test_parity_releases_read_the_parity_ci_job() -> None:
    # Parity's suite runs in parity-ci.yml, not packages.yml. A renamed job
    # would leave every parity release waiting.
    paths, workflow, prefixes = NG.PACKAGES["parity"]
    payload = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    push = payload[True]["push"]
    assert push["branches"] == ["main"]
    assert {f"{path}/**" for path in paths} <= set(push["paths"])
    names = [job["name"] for job in payload["jobs"].values()]
    for prefix in prefixes:
        assert any(name.startswith(prefix) for name in names), prefix


# Proposal A (scripts/ci/post_merge_batching.md): a green push run on a later
# first-parent commit whose package tree is identical to the subject's counts.

FLOW_JOBS = [
    {"name": "flow core lint (ruff, mypy)", "conclusion": "success"},
    {"name": "flow core unit (shard 1/2)", "conclusion": "success"},
    {"name": "flow core unit (shard 2/2)", "conclusion": "success"},
    {"name": "flow core critical (golden)", "conclusion": "success"},
]
SKIPPED_JOBS = [{**job, "conclusion": "skipped"} for job in FLOW_JOBS]


def _repo(tmp_path: Path) -> tuple[callable, dict[str, str]]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(name: str, path: str, text: str) -> str:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git("add", "-A")
        git("commit", "-qm", name)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    shas = {
        "base": commit("base", "packages/flow/a.py", "0"),
        "subject": commit("subject", "packages/flow/a.py", "1"),
        "batched": commit("batched", "openadapt/x.py", "1"),
        "later": commit("later", "openadapt/x.py", "2"),
        "tip": commit("tip", "README.md", "x"),
    }
    # A side branch off the subject that main never merged.
    git("checkout", "-qb", "side", shas["subject"])
    shas["side"] = commit("side", "notes.md", "side")
    git("checkout", "-q", "main")
    return git, shas


def _main(monkeypatch, tmp_path, runs: list[dict], jobs: dict[int, list[dict]]):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    calls = []

    def fake_gh(path: str, key: str, paginate: bool = True) -> list[dict]:
        calls.append(path)
        if key == "jobs":
            run_id = int(path.split("/runs/")[1].split("/")[0])
            return jobs.get(run_id, [])
        if "head_sha=" in path:
            sha = path.split("head_sha=")[1].split("&")[0]
            return [run for run in runs if run["head_sha"] == sha]
        return [run for run in runs if run["conclusion"] == "success"]

    monkeypatch.setattr(NG, "_gh", fake_gh)
    out = tmp_path / "out"
    code = NG.main(["flow", "--tip", "HEAD", "--github-output", str(out)])
    return code, (out.read_text() if out.exists() else ""), calls


def _green(sha: str, run_id: int) -> dict:
    return _run(id=run_id, head_sha=sha, html_url=f"https://example/{run_id}")


def test_candidates_run_from_the_tip_back_to_the_subject(tmp_path: Path) -> None:
    _, shas = _repo(tmp_path)
    import os

    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        assert NG.candidates(shas["tip"], shas["subject"]) == [
            shas["tip"],
            shas["later"],
            shas["batched"],
            shas["subject"],
        ]
        assert NG.tree_equal(shas["subject"], shas["tip"], ["packages/flow"])
        assert not NG.tree_equal(shas["base"], shas["tip"], ["packages/flow"])
    finally:
        os.chdir(cwd)


def test_a_later_green_run_with_the_package_jobs_is_accepted(
    tmp_path: Path, monkeypatch
) -> None:
    # The subject's push was batched: it has no run of its own.
    _, shas = _repo(tmp_path)
    runs = [_green(shas["later"], 11), _green(shas["tip"], 12)]
    code, out, _ = _main(monkeypatch, tmp_path, runs, {11: FLOW_JOBS, 12: SKIPPED_JOBS})
    assert code == 0
    assert out == f"sha={shas['later']}\nrun_id=11\n"


def test_a_later_green_run_without_the_package_jobs_is_refused(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _, shas = _repo(tmp_path)
    runs = [_green(shas["later"], 11), _green(shas["tip"], 12)]
    code, out, _ = _main(
        monkeypatch, tmp_path, runs, {11: SKIPPED_JOBS, 12: SKIPPED_JOBS}
    )
    assert code == 1 and out == ""
    assert "Refusing to release flow" in capsys.readouterr().err


def test_a_run_on_a_commit_off_the_first_parent_path_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    _, shas = _repo(tmp_path)
    code, out, calls = _main(
        monkeypatch, tmp_path, [_green(shas["side"], 13)], {13: FLOW_JOBS}
    )
    assert code == 1 and out == ""
    assert not any("/runs/13/" in call for call in calls)


def test_a_run_from_another_branch_or_event_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    _, shas = _repo(tmp_path)
    runs = [
        {**_green(shas["later"], 14), "head_branch": "feature"},
        {**_green(shas["later"], 15), "event": "workflow_dispatch"},
        {**_green(shas["later"], 16), "repository": {"full_name": "fork/OpenAdapt"}},
    ]
    code, _, _ = _main(
        monkeypatch, tmp_path, runs, {14: FLOW_JOBS, 15: FLOW_JOBS, 16: FLOW_JOBS}
    )
    assert code == 1


def test_a_package_tree_change_after_the_subject_is_refused(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # A wrong subject must fail closed: pretend git named the base commit.
    _, shas = _repo(tmp_path)
    monkeypatch.setattr(NG, "subject", lambda tip, paths: shas["base"])
    code, out, _ = _main(
        monkeypatch, tmp_path, [_green(shas["later"], 17)], {17: FLOW_JOBS}
    )
    assert code == 1 and out == ""
    assert "differs from" in capsys.readouterr().err


def test_a_stale_subject_with_its_own_green_run_is_refused(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # A wrong subject with a green run of its own compares to itself; the
    # check against the build tip's tree must still refuse it.
    _, shas = _repo(tmp_path)
    monkeypatch.setattr(NG, "subject", lambda tip, paths: shas["base"])
    code, out, _ = _main(
        monkeypatch, tmp_path, [_green(shas["base"], 24)], {24: FLOW_JOBS}
    )
    assert code == 1 and out == ""
    assert "the build tip" in capsys.readouterr().err


def test_the_subject_own_run_still_releases(tmp_path: Path, monkeypatch) -> None:
    _, shas = _repo(tmp_path)
    code, out, _ = _main(
        monkeypatch, tmp_path, [_green(shas["subject"], 18)], {18: FLOW_JOBS}
    )
    assert code == 0
    assert out == f"sha={shas['subject']}\nrun_id=18\n"


def test_the_newest_qualifying_commit_wins(tmp_path: Path, monkeypatch) -> None:
    _, shas = _repo(tmp_path)
    runs = [_green(shas["subject"], 19), _green(shas["batched"], 20)]
    code, out, _ = _main(monkeypatch, tmp_path, runs, {19: FLOW_JOBS, 20: FLOW_JOBS})
    assert code == 0
    assert out == f"sha={shas['batched']}\nrun_id=20\n"


def test_later_run_lookups_are_bounded_but_the_subject_is_always_checked(
    tmp_path: Path, monkeypatch
) -> None:
    _, shas = _repo(tmp_path)
    monkeypatch.setattr(NG, "MAX_LATER_RUNS", 1)
    runs = [
        _green(shas["tip"], 21),
        _green(shas["later"], 22),
        _green(shas["subject"], 23),
    ]
    code, out, calls = _main(
        monkeypatch,
        tmp_path,
        runs,
        {21: SKIPPED_JOBS, 22: FLOW_JOBS, 23: FLOW_JOBS},
    )
    assert code == 0
    assert out == f"sha={shas['subject']}\nrun_id=23\n"
    assert not any("/runs/22/" in call for call in calls)


def test_five_skipped_later_runs_do_not_hide_the_qualifying_one(
    tmp_path: Path, monkeypatch
) -> None:
    # The subject has no run; five newer runs skipped flow before the batch
    # run that tested it.
    git, shas = _repo(tmp_path)
    newer = []
    for n in range(5):
        (tmp_path / "docs.md").write_text(str(n))
        git("add", "-A")
        git("commit", "-qm", f"docs {n}")
        newer.append(git("rev-parse", "HEAD"))
    runs = [_green(sha, 30 + n) for n, sha in enumerate(newer)]
    runs.append(_green(shas["later"], 40))
    jobs = {30 + n: SKIPPED_JOBS for n in range(5)} | {40: FLOW_JOBS}
    code, out, _ = _main(monkeypatch, tmp_path, runs, jobs)
    assert code == 0
    assert out == f"sha={shas['later']}\nrun_id=40\n"


def test_a_truncated_search_says_so(tmp_path: Path, monkeypatch, capsys) -> None:
    _, shas = _repo(tmp_path)
    monkeypatch.setattr(NG, "MAX_LATER_RUNS", 1)
    runs = [_green(shas["tip"], 41), _green(shas["later"], 42)]
    code, out, calls = _main(
        monkeypatch, tmp_path, runs, {41: SKIPPED_JOBS, 42: FLOW_JOBS}
    )
    assert code == 1 and out == ""
    assert not any("/runs/42/" in call for call in calls)
    assert "1 older later green run(s) were not inspected" in capsys.readouterr().err


def test_a_merged_second_parent_commit_with_the_same_tree_is_refused(
    tmp_path: Path, monkeypatch
) -> None:
    # The side commit is on main's history (merged), descends from the
    # subject and has flow's tree, but it is not on the first-parent path.
    git, shas = _repo(tmp_path)
    git("merge", "-q", "--no-ff", "-m", "merge side", "side")
    monkeypatch.chdir(tmp_path)
    assert NG.is_ancestor(shas["side"], "HEAD")
    assert NG.is_ancestor(shas["subject"], shas["side"])
    assert NG.tree_equal(shas["side"], "HEAD", ["packages/flow"])
    code, out, calls = _main(
        monkeypatch, tmp_path, [_green(shas["side"], 43)], {43: FLOW_JOBS}
    )
    assert code == 1 and out == ""
    assert not any("/runs/43/" in call for call in calls)


def test_a_readme_only_change_invalidates_the_launcher_green_run(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # README.md is the launcher wheel's description, so a later README.md
    # commit becomes the launcher's subject and needs a run of its own.
    git, _ = _repo(tmp_path)
    old = git("rev-parse", "HEAD~1")  # "later", which changed openadapt/
    (tmp_path / "README.md").write_text("new description")
    git("add", "-A")
    git("commit", "-qm", "readme")
    readme = git("rev-parse", "HEAD")
    monkeypatch.chdir(tmp_path)
    assert NG.subject("HEAD", NG.PACKAGES["launcher"][0]) == readme
    assert not NG.tree_equal(old, readme, NG.PACKAGES["launcher"][0])
    for shipped in ("README.md", "LICENSE", "CHANGELOG.md"):
        assert shipped in NG.PACKAGES["launcher"][0]

    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    runs = [_run(id=44, head_sha=old, html_url="https://example/44")]

    def fake_gh(path: str, key: str, paginate: bool = True) -> list[dict]:
        if key == "jobs":
            return [{"name": "run-ci (ubuntu-latest, 3.12)", "conclusion": "success"}]
        if "head_sha=" in path:
            sha = path.split("head_sha=")[1].split("&")[0]
            return [run for run in runs if run["head_sha"] == sha]
        return runs

    monkeypatch.setattr(NG, "_gh", fake_gh)
    assert NG.main(["launcher", "--tip", "HEAD"]) == 1
    assert "Refusing to release launcher" in capsys.readouterr().err
