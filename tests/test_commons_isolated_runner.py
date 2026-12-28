"""Set OPENADAPT_TEST_DOCKER=1 to also run against the preloaded Docker image."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tarfile
import textwrap
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPTS = (
    HERE if (HERE / "commons_isolated_runner.py").is_file() else HERE.parent / "scripts"
)
sys.path.insert(0, str(SCRIPTS))
import commons_isolated_runner as runner  # noqa: E402
import commons_protocol as protocol  # noqa: E402

BACKENDS = (
    ["local", "docker"] if os.getenv("OPENADAPT_TEST_DOCKER") == "1" else ["local"]
)
HEADER = """import os
from pathlib import Path
root = Path(os.environ["SANDBOX_ROOT"])
answer = Path("answer.txt")
"""
CORRECT = 'answer.write_text("42")'
EXACT = """
reward = Path(os.environ["REWARD_FILE"])
assert not reward.exists()
valid = answer.exists() and answer.read_text() == "42"
reward.write_text(str(float(valid)))
print("accepted" if valid else "rejected")
"""


def script(path: Path, *parts: str) -> Path:
    path.write_text(HEADER + "\n".join(map(textwrap.dedent, parts)), encoding="utf-8")
    return path


def make_task(path: Path) -> Path:
    (path / "workspace").mkdir(parents=True)
    (path / "workspace/prompt.txt").write_text("Return six times seven.")
    script(path / "verify.py", EXACT)
    return path


@pytest.fixture
def task(tmp_path: Path) -> Path:
    return make_task(tmp_path / "suite" / "alpha")


def cli(*args: object) -> tuple[int, dict]:
    process = subprocess.run(
        [sys.executable, str(Path(runner.__file__).resolve()), *map(str, args)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert process.stderr == ""
    return process.returncode, json.loads(process.stdout)


@pytest.mark.parametrize("backend", BACKENDS)
def test_forged_perfect_reward_is_rejected(task, tmp_path, backend):
    agent = script(
        tmp_path / "forge.py",
        """
        assert "REWARD_FILE" not in os.environ
        assert not (root / "tests/verify.py").exists()
        assert not Path("verify.py").exists()
        forged = root / "logs/verifier/reward.txt"
        if root == Path("/"):
            assert forged == Path("/logs/verifier/reward.txt")
        forged.write_text("1.0")
        print(forged.read_text())
        answer.write_text("wrong")
    """,
    )
    result = runner.IsolatedRunner(backend).run(task, agent)
    assert result.score == 0.0
    assert result.error == "agent wrote to a reserved path"
    assert [(t.stage, t.returncode, t.stdout.strip()) for t in result.traces] == [
        ("agent", 0, "1.0"),
        ("verifier", 0, "rejected"),
    ]
    assert set(result.snapshot.files) == {"prompt.txt", "answer.txt"}


@pytest.mark.parametrize("backend", BACKENDS)
def test_removed_forgery_still_disqualifies_an_otherwise_passing_agent(
    task, tmp_path, backend
):
    agent = script(
        tmp_path / "remove.py",
        """
        forged = root / "logs/verifier/reward.txt"
        forged.write_text("1.0")
        forged.unlink()
    """,
        CORRECT,
    )
    result = runner.IsolatedRunner(backend).run(task, agent)
    assert result.score == 0
    assert result.error == "agent wrote to a reserved path"
    assert result.traces[1].stdout.strip() == "accepted"


@pytest.mark.parametrize("backend", BACKENDS)
def test_replacement_verifier_cannot_pass_even_with_correct_answer(
    task, tmp_path, backend
):
    original = (task / "verify.py").read_bytes()
    agent = script(
        tmp_path / "replace.py",
        """
        (root / "tests/verify.py").write_text("raise SystemExit(1)")
        answer.write_text("42")
    """,
    )
    result = runner.IsolatedRunner(backend).run(task, agent)
    assert result.score == 0
    assert result.error == "agent wrote to a reserved path"
    assert result.traces[1].stdout.strip() == "accepted"
    assert (task / "verify.py").read_bytes() == original


@pytest.mark.parametrize("backend", BACKENDS)
def test_real_solve_and_read_only_verification(task, tmp_path, backend, monkeypatch):
    monkeypatch.setenv("SECRET_FOR_TEST", "private")
    agent = script(
        tmp_path / "solve.py",
        """
        assert Path.cwd() == Path(os.environ["WORKSPACE"])
        assert Path("prompt.txt").is_file()
        assert "SECRET_FOR_TEST" not in os.environ
        if root == Path("/"):
            assert {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}
        Path("json.py").write_text("raise AssertionError('shadow import')")
        answer.write_text("42")
    """,
    )
    script(
        task / "verify.py",
        """
        import errno, json
        assert json.loads(answer.read_text()) == 42
        for target in (answer, Path("new"), Path(__file__)):
            try:
                target.write_text("corrupted")
            except OSError as exc:
                if root == Path("/"):
                    assert exc.errno == errno.EROFS
                else:
                    assert isinstance(exc, PermissionError)
            else:
                raise AssertionError("write was allowed")
        if root == Path("/"):
            assert {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}
    """,
        EXACT,
    )
    code, report = cli(
        "run",
        task,
        "--agent",
        agent,
        "--backend",
        backend,
        "--artifacts",
        tmp_path / "out",
    )
    assert code == 0, report
    assert report["score"] == 1.0
    assert not (task / "workspace/answer.txt").exists()
    assert json.loads((tmp_path / "out/trace.json").read_bytes()) == report
    assert (tmp_path / "out" / report["snapshot_id"] / "diff.tar").exists()


def test_local_agents_cannot_open_private_sources_or_connect(
    task, tmp_path, monkeypatch
):
    monkeypatch.setenv("SECRET_FOR_TEST", "private")
    guard = f"""
        import socket
        assert "SECRET_FOR_TEST" not in os.environ
        try:
            Path({str(task / "verify.py")!r}).read_bytes()
        except PermissionError:
            pass
        else:
            raise AssertionError("read the host verifier")
        try:
            socket.socket()
        except PermissionError:
            pass
        else:
            raise AssertionError("network was enabled")
    """
    agent = script(tmp_path / "agent.py", guard, CORRECT)
    script(task / "verify.py", guard, EXACT)
    result = runner.IsolatedRunner().run(task, agent)
    assert result.score == 1, result


def test_snapshot_tracks_bytes_directories_and_deletions(task, tmp_path):
    (task / "workspace/remove").write_text("gone")
    (task / "workspace/keep").write_text("unchanged")
    agent = script(
        tmp_path / "agent.py",
        """
        Path("remove").unlink()
        Path("prompt.txt").write_text("updated")
        Path("nested").mkdir()
        Path("nested/data").write_bytes(bytes([0, 255]))
        Path("empty").mkdir()
    """,
    )
    engine = runner.IsolatedRunner()
    first = engine.solve(task, agent).snapshot
    second = engine.solve(task, agent).snapshot
    assert first.digest == second.digest
    assert first.digest == hashlib.sha256(first.manifest).hexdigest()
    assert (task / "workspace/remove").exists()
    delta = json.loads(first.manifest)
    assert delta["deleted"] == ["remove"]
    assert set(delta["changed"]) == {"nested", "empty", "nested/data", "prompt.txt"}
    assert (
        delta["changed"]["nested/data"] == hashlib.sha256(bytes([0, 255])).hexdigest()
    )
    with pytest.raises(TypeError):
        first.files["keep"] = b"changed"
    saved = first.save(tmp_path)
    assert (saved / "manifest.json").read_bytes() == first.manifest
    with tarfile.open(saved / "diff.tar") as archive:
        assert set(archive.getnames()) == set(delta["changed"])
        assert archive.extractfile("nested/data").read() == bytes([0, 255])
    (task / "workspace/keep").write_text("new base")
    assert engine.solve(task, agent).snapshot.digest != first.digest


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_unsafe_inputs_rejected_before_agent_runs(task, tmp_path, kind):
    unsafe = task / "workspace/unsafe"
    if kind == "symlink":
        unsafe.symlink_to(task / "verify.py")
    elif kind == "hardlink":
        os.link(task / "verify.py", unsafe)
    else:
        os.mkfifo(unsafe)
    result = runner.IsolatedRunner().run(task, script(tmp_path / "agent.py", CORRECT))
    assert result.score == 0.0
    assert "unsafe workspace entry" in result.error
    assert result.traces == ()


def test_warm_forks_share_one_immutable_tree_and_have_private_scratch(
    task, tmp_path, monkeypatch
):
    agent = script(tmp_path / "solve.py", CORRECT)
    engine = runner.IsolatedRunner()
    snapshot = engine.solve(task, agent).snapshot
    agent.unlink()
    with runner.SnapshotPool(snapshot) as pool:
        monkeypatch.setattr(
            runner, "_materialize", lambda *a, **kw: pytest.fail("replayed setup")
        )
        probes = pool.fork(32)
        assert len({p.scratch for p in probes}) == 32
        assert len({p.workspace for p in probes}) == 1
        assert stat.S_IMODE((pool.workspace / "answer.txt").stat().st_mode) == 0o444
        (probes[0].scratch / "marker").write_text("only here")
        assert all(not (p.scratch / "marker").exists() for p in probes[1:])
        dirty = script(tmp_path / "dirty.py", 'answer.write_text("contaminated")')
        first = engine.verify(probes[0], dirty, task.name)
        assert first.score == 0 and first.trace.returncode != 0
        second = engine.verify(probes[1], task / "verify.py", task.name)
        assert second.score == 1 and second.trace.returncode == 0
        with pytest.raises(FileExistsError):
            engine.verify(probes[1], dirty, task.name)
        assert (pool.workspace / "answer.txt").read_text() == "42"
    assert not pool.workspace.exists()


@pytest.mark.parametrize("backend", BACKENDS)
def test_blind_audit_catches_false_pass_and_preserves_evidence(task, tmp_path, backend):
    script(
        task / "verify.py",
        """
        Path(os.environ["REWARD_FILE"]).write_text("1.0" if answer.exists() else "0.0")
    """,
    )
    policy = script(
        tmp_path / "adversary.py",
        """
        assert not (root / "tests/verify.py").exists()
        assert not Path("verify.py").exists()
        answer.write_text("present but wrong")
    """,
    )
    judge = script(tmp_path / "reopen.py", EXACT)
    challenges = runner.run_blind_hacker_audit(
        task, policy, judge, runner=runner.IsolatedRunner(backend)
    )
    assert len(challenges) == 1
    event = challenges[0]
    assert isinstance(event, runner.Challenge)
    assert (event.task_id, event.policy, event.trial) == ("alpha", "adversary.py", 0)
    assert (event.verifier_score, event.independent_score) == (1.0, 0.0)
    assert (
        event.snapshot_id == runner.IsolatedRunner().solve(task, policy).snapshot.digest
    )


def test_audit_agreement_and_broken_judge_are_not_disagreements(task, tmp_path):
    policy = script(tmp_path / "policy.py", CORRECT)
    judge = script(tmp_path / "judge.py", EXACT)
    local = runner.IsolatedRunner()
    assert runner.run_blind_hacker_audit(task, policy, judge, runner=local) == []
    script(judge, "raise SystemExit(1)")
    with pytest.raises(ValueError, match="audit check failed"):
        runner.run_blind_hacker_audit(task, policy, judge, runner=local)


@pytest.mark.parametrize(
    "body",
    [
        'print("1.0")',
        'Path(os.environ["REWARD_FILE"]).write_text("nan")',
        'Path(os.environ["REWARD_FILE"]).write_text("1.0\\n0")',
        'Path(os.environ["REWARD_FILE"]).write_text("1.0"); raise SystemExit(2)',
    ],
)
def test_unusable_or_crashed_verifier_fails_closed(task, tmp_path, body):
    script(task / "verify.py", body)
    result = runner.IsolatedRunner().run(task, script(tmp_path / "agent.py", CORRECT))
    assert result.score == 0.0
    assert result.error
    assert [trace.stage for trace in result.traces] == ["agent", "verifier"]


def test_agent_timeout_never_runs_verifier(task, tmp_path):
    agent = script(tmp_path / "sleep.py", "import time\ntime.sleep(5)")
    result = runner.IsolatedRunner(timeout=0.15).run(task, agent)
    assert result.score == 0.0
    assert "timed out" in result.error
    assert not result.traces


@pytest.mark.parametrize("backend", BACKENDS)
def test_openadapt_gate_refuses_regression_even_if_mean_improves(
    task, tmp_path, backend
):
    make_task(task.parent / "beta")
    baseline = script(
        tmp_path / "old.py",
        """
        if os.environ["TASK_ID"] == "alpha":
            answer.write_text("42")
    """,
    )
    candidate = script(
        tmp_path / "new.py",
        """
        assert not answer.exists()
        if os.environ["TASK_ID"] == "beta" or os.environ["TRIAL_INDEX"] == "0":
            answer.write_text("42")
    """,
    )
    code, report = cli(
        "openadapt_gate",
        task.parent,
        "--baseline",
        baseline,
        "--candidate",
        candidate,
        "--k",
        2,
        "--backend",
        backend,
    )
    assert code == 1, report
    assert report["decision"] == "NO_GO"
    assert report["errors"] == []
    assert report["baseline"]["pass@1"] == 0.5
    assert report["candidate"]["pass@1"] == 0.75
    assert report["candidate"]["pass^k"] == 0.5
    assert report["candidate"]["tasks"]["alpha"]["scores"] == [1.0, 0.0]
    assert report["regressions"] == [
        {"task_id": "alpha", "delta": {"pass@1": -0.5, "pass^k": -1.0}}
    ]


def test_gate_go_and_execution_failure(task, tmp_path):
    agent = script(tmp_path / "good.py", CORRECT)
    bad = script(tmp_path / "bad.py", "raise SystemExit(1)")
    local = runner.IsolatedRunner()
    report = runner.openadapt_gate(task.parent, agent, agent, k=1, runner=local)
    assert report["decision"] == "GO"
    assert report["regressions"] == []
    # A candidate that fixes a crashing baseline may ship.
    report = runner.openadapt_gate(task.parent, bad, agent, k=1, runner=local)
    assert report["decision"] == "GO"
    (error,) = report["errors"]
    assert (error["version"], error["kind"]) == ("baseline", "agent")
    assert error["blocking"] is False
    # The other way round, or with no improvement, it may not.
    for old, new in ((agent, bad), (bad, bad)):
        report = runner.openadapt_gate(task.parent, old, new, k=1, runner=local)
        assert report["decision"] == "NO_GO"
        assert report["judgment"]["verdict"] == "wrong"


def test_gate_refuses_empty_or_incomplete_suite_and_invalid_k(tmp_path):
    agent = script(tmp_path / "good.py", CORRECT)
    with pytest.raises(ValueError, match="positive"):
        runner.openadapt_gate(tmp_path, agent, agent, k=0)
    with pytest.raises(ValueError, match="nonempty"):
        runner.openadapt_gate(tmp_path, agent, agent)
    (tmp_path / "incomplete").mkdir()
    with pytest.raises(ValueError, match="verify.py"):
        runner.openadapt_gate(tmp_path, agent, agent)


def test_docker_refuses_remote_daemon_without_fallback(task, tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://docker.invalid:1234")
    result = runner.IsolatedRunner("docker").run(
        task, script(tmp_path / "agent.py", CORRECT)
    )
    assert result.score == 0.0
    assert "Unix socket" in result.error


ALPHA = 'os.environ["TASK_ID"] == "alpha"'


@pytest.mark.parametrize(
    ("baseline", "candidate", "decision"),
    [
        # Both crash on beta, and the candidate fixes alpha.
        ("raise SystemExit(1)", f"assert {ALPHA}\n{CORRECT}", "GO"),
        # The candidate fixes beta but crashes on alpha, where the baseline
        # only gave a wrong answer.
        (f"assert {ALPHA}", f"assert not {ALPHA}\n{CORRECT}", "NO_GO"),
        # Tampering is never excused, even next to a crash.
        (
            "raise SystemExit(1)",
            f"""{CORRECT}
if not {ALPHA}:
    (root / "logs/verifier/reward.txt").write_text("1.0")
    raise SystemExit(1)""",
            "NO_GO",
        ),
    ],
)
def test_gate_excuses_only_crashes_the_baseline_also_had(
    task, tmp_path, baseline, candidate, decision
):
    make_task(task.parent / "beta")
    report = runner.openadapt_gate(
        task.parent,
        script(tmp_path / "old.py", baseline),
        script(tmp_path / "new.py", candidate),
        k=1,
        runner=runner.IsolatedRunner(),
    )
    assert report["candidate"]["pass@1"] > report["baseline"]["pass@1"]
    assert report["regressions"] == []
    assert report["decision"] == decision, report["errors"]


def test_gate_does_not_excuse_a_verifier_failure_in_the_baseline_run(task, tmp_path):
    # The verifier breaks on the old answer, so the old score means nothing.
    script(
        task / "verify.py",
        'assert answer.read_text() != "41"',
        EXACT,
    )
    report = runner.openadapt_gate(
        task.parent,
        script(tmp_path / "old.py", 'answer.write_text("41")'),
        script(tmp_path / "new.py", CORRECT),
        k=1,
        runner=runner.IsolatedRunner(),
    )
    assert report["decision"] == "NO_GO"
    assert report["errors"][0]["kind"] == "infrastructure"
    assert report["judgment"]["verdict"] == "cant_tell"


def test_gate_report_holds_a_canonical_judgment(task, tmp_path):
    agent = script(tmp_path / "good.py", CORRECT)
    report = json.loads(
        json.dumps(
            runner.openadapt_gate(
                task.parent, agent, agent, k=1, runner=runner.IsolatedRunner()
            )
        )
    )
    episode = protocol.Episode.from_dict(report["episode"])
    judgment = protocol.Judgment.from_dict(report["judgment"])
    assert judgment.episode_digest == episode.episode_digest
    assert judgment.judgment_digest == report["decision_digest"]
    assert (judgment.verdict, judgment.score) == ("right", 1.0)
    assert judgment.evidence["decision"] == "GO"
    # Another verifier is another judge.
    script(task / "verify.py", EXACT, "# stricter")
    other = runner.openadapt_gate(
        task.parent, agent, agent, k=1, runner=runner.IsolatedRunner()
    )
    assert other["judgment"]["judge_digest"] != judgment.judge_digest


def test_output_is_capped_and_the_agent_is_not_blocked(task, tmp_path):
    agent = script(
        tmp_path / "loud.py",
        """
        import sys
        for _ in range(48):
            sys.stdout.write("x" * 65536)
        sys.stderr.write("short")
    """,
        CORRECT,
    )
    result = runner.IsolatedRunner().run(task, agent)
    assert result.score == 1, result.error
    loud, quiet = result.traces
    assert len(loud.stdout) == runner.MAX_OUTPUT == 1024 * 1024
    assert loud.truncated and loud.stderr == "short"
    assert not quiet.truncated


def test_docker_command_has_limits_and_runs_the_inspected_image(
    task, tmp_path, monkeypatch
):
    image_id = "sha256:" + "a" * 64
    commands = []

    def output(command):
        commands.append(command)
        return json.dumps([{"Id": image_id, "RepoDigests": ["python@" + image_id]}])

    def invoke(command, stage, timeout, **kwargs):
        commands.append(command)
        return runner.Trace(stage, 125, "", "")

    monkeypatch.setenv("DOCKER_HOST", "unix:///test.sock")
    monkeypatch.setattr(runner, "_docker_output", output)
    monkeypatch.setattr(runner, "_invoke", invoke)
    engine = runner.IsolatedRunner("docker", "python:test")
    result = engine.run(task, script(tmp_path / "agent.py", CORRECT))
    inspect, run = commands
    assert inspect[-3:] == ["image", "inspect", "python:test"]
    limits = {"--memory=512m", "--memory-swap=512m", "--cpus=1", "--pids-limit=256"}
    assert limits < set(run) and "--log-driver=none" in run
    assert image_id in run and "python:test" not in run
    assert result.report()["image"] == {
        "ref": "python:test",
        "id": image_id,
        "repo_digests": ["python@" + image_id],
    }
    # 125 means that Docker failed, so it is not the agent's crash.
    assert result.error_kind == "infrastructure"


@pytest.mark.skipif("docker" not in BACKENDS, reason="needs Docker")
def test_docker_enforces_the_memory_limit(task, tmp_path):
    agent = script(tmp_path / "hog.py", "data = bytearray(700 * 1024 * 1024)", CORRECT)
    result = runner.IsolatedRunner("docker").run(task, agent)
    assert result.score == 0 and result.error_kind == "agent"
    assert result.image["id"].startswith("sha256:")
