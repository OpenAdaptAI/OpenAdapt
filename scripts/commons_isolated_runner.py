#!/usr/bin/env python3
"""Run file-based Commons tasks offline with Python 3.10+.

    python commons_isolated_runner.py run suite/budget --agent old.py --backend docker
    python commons_isolated_runner.py openadapt_gate suite --baseline old.py --candidate new.py --k 3

Each suite child is a task with a private verify.py and optional public
workspace/ tree. Supply standalone Python scripts. Both stages start in the
workspace and get TASK_ID, TRIAL_INDEX (zero based), WORKSPACE and SANDBOX_ROOT.
Only the verifier gets REWARD_FILE. Write exactly 0 or 1 (optionally .0) there.
The agent's /tests and /logs/verifier are empty decoys. Writes there or to
tests/, verify.py or logs/verifier/reward.txt under the workspace disqualify it.
Wrap library verifiers in a script that reads data and writes this result.
Never execute agent data in a verifier. Only workspace contents persist.

Docker requires a local Unix socket and a preloaded, trusted Python image
without task secrets. It runs separate containers with no external network.
Local mode simulates the layout for trusted Python fixtures. Its audit hook
catches ordinary file and network mistakes. It cannot contain hostile code.
Use Docker for untrusted agents and enterprise qualification.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import Any

DEFAULT_IMAGE = "python:3.12-slim-bookworm"
MAX_FILES = 10_000
MAX_BYTES = 256 * 1024 * 1024
TRACE_BYTES = 64 * 1024
Tree = Mapping[str, bytes | None]  # None represents an empty or nonempty directory.


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _capture(root: Path) -> Tree:
    """Read a stopped stage's data, without following links or opening devices."""
    files = {}
    size = 0

    def visit(directory: Path) -> None:
        nonlocal size
        for path in directory.iterdir():
            name = path.relative_to(root).as_posix()
            info = path.lstat()
            if len(files) >= MAX_FILES or name.count("/") >= 100:
                raise ValueError("workspace has too many entries or levels")
            if stat.S_ISDIR(info.st_mode):
                files[name] = None
                visit(path)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                size += info.st_size
                if size > MAX_BYTES:
                    raise ValueError("workspace exceeds size limit")
                files[name] = path.read_bytes()
            else:
                raise ValueError(f"unsafe workspace entry: {name!r}")

    visit(root)
    return MappingProxyType(files)


def _materialize(tree: Tree, root: Path, *, readonly: bool) -> None:
    root.mkdir()
    directories = [root]
    for name, data in tree.items():
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("invalid snapshot path")
        path = root / name
        if data is None:
            path.mkdir()
            directories.append(path)
        else:
            path.write_bytes(data)
            path.chmod(0o444 if readonly else 0o600)
    if readonly:
        for directory in directories:
            directory.chmod(0o555)


def _hashes(tree: Tree) -> dict[str, str | None]:
    return {p: _digest(data) if data is not None else None for p, data in tree.items()}


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Snapshot:
    """Immutable post-solve data plus a canonical content-addressed delta."""

    files: Tree
    manifest: bytes

    @classmethod
    def capture(cls, before: Tree, workspace: Path) -> Snapshot:
        after = _capture(workspace)
        old, new = _hashes(before), _hashes(after)
        manifest = {
            "base_sha256": _digest(_canonical(old)),
            "changed": {p: new[p] for p in new if p not in old or old[p] != new[p]},
            "deleted": sorted(old.keys() - new.keys()),
        }
        return cls(after, _canonical(manifest))

    @property
    def digest(self) -> str:
        return _digest(self.manifest)

    def save(self, directory: Path) -> Path:
        """Store the delta under its SHA-256. Deletions live in the manifest."""
        target = directory / self.digest
        target.mkdir(parents=True, exist_ok=True)
        (target / "manifest.json").write_bytes(self.manifest)
        with tarfile.open(target / "diff.tar", "w") as archive:
            for name in sorted(json.loads(self.manifest)["changed"]):
                entry = tarfile.TarInfo(name)
                data = self.files[name]
                if data is None:
                    entry.type = tarfile.DIRTYPE
                    entry.mode = 0o555
                    archive.addfile(entry)
                else:
                    entry.mode = 0o444
                    entry.size = len(data)
                    archive.addfile(entry, io.BytesIO(data))
        return target


@dataclass(frozen=True)
class Probe:
    workspace: Path
    scratch: Path

    def prepare(self) -> None:
        # A probe is single use. Never accept a stale result from a previous run.
        (self.scratch / "logs/verifier").mkdir(parents=True)
        (self.scratch / "tests").mkdir()

    def decoy_state(self) -> tuple[int, ...] | None:
        """Check directory change times too, to catch writes removed before exit."""
        markers = []
        for path in (self.scratch / "logs/verifier", self.scratch / "tests"):
            try:
                info = path.lstat()
                if not stat.S_ISDIR(info.st_mode) or any(path.iterdir()):
                    return None
                markers.extend((info.st_ino, info.st_ctime_ns))
            except OSError:
                return None
        return tuple(markers)


class SnapshotPool:
    """Materialize once. Fork by allocating only private scratch space."""

    def __init__(self, snapshot: Snapshot, *, directory: Path | None = None):
        self._temp = tempfile.TemporaryDirectory(dir=directory)
        self._root = Path(self._temp.name).resolve()
        self.workspace = self._root / "workspace"
        _materialize(snapshot.files, self.workspace, readonly=True)

    def fork(self, n: int = 1) -> list[Probe]:
        if n < 1:
            raise ValueError("fork count must be positive")
        return [
            Probe(self.workspace, Path(tempfile.mkdtemp(dir=self._root)))
            for _ in range(n)
        ]

    def __enter__(self) -> SnapshotPool:
        return self

    def __exit__(self, *exc: object) -> None:
        self._temp.cleanup()


@dataclass(frozen=True)
class Trace:
    stage: str
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class Solve:
    snapshot: Snapshot
    trace: Trace
    tampered: bool


@dataclass(frozen=True)
class Verdict:
    score: float
    trace: Trace
    error: str | None = None


@dataclass(frozen=True)
class Result:
    score: float
    snapshot: Snapshot | None
    traces: tuple[Trace, ...]
    error: str | None = None

    def report(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "snapshot_id": self.snapshot.digest if self.snapshot else None,
            "traces": [asdict(trace) for trace in self.traces],
            "error": self.error,
        }


def _local_worker(script: Path) -> None:
    """Guard cooperative scripts in a fresh isolated Python interpreter."""
    root = Path(os.environ["SANDBOX_ROOT"])
    work = Path.cwd()
    writable = [root / "logs"]
    if "REWARD_FILE" not in os.environ:
        writable += [work, root / "tests"]
    readable = [root, work, *(Path(p) for p in sys.path)]
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def check(path: object, writing: bool) -> None:
        if isinstance(path, int):
            raise PermissionError("descriptor access disabled")
        target = Path(os.fsdecode(path)).resolve()
        if not any(
            target.is_relative_to(p) for p in (writable if writing else readable)
        ):
            raise PermissionError(f"outside stage permissions: {target}")

    def audit(event: str, args: tuple) -> None:
        if event.startswith(
            (
                "socket.",
                "subprocess.",
                "ctypes.",
                "os.exec",
                "os.spawn",
                "os.posix_spawn",
                "os.fork",
                "os.system",
                "os.kill",
            )
        ):
            raise PermissionError(f"disabled in local simulation: {event}")
        if event == "open":
            check(args[0], bool(args[2] & write_flags))
        elif event in ("os.listdir", "os.scandir", "os.chdir"):
            check(args[0] or ".", False)
        elif event in ("os.link", "os.symlink", "os.chmod", "os.chown"):
            raise PermissionError(f"disabled in local simulation: {event}")
        elif event in ("os.mkdir", "os.remove", "os.rmdir", "os.utime", "os.truncate"):
            check(args[0], True)
        elif event == "os.rename":
            check(args[0], True)
            check(args[1], True)

    sys.argv = [str(script)]
    sys.addaudithook(audit)
    namespace = {"__name__": "__main__", "__file__": str(script)}
    exec(compile(script.read_bytes(), str(script), "exec"), namespace)


def _reward(path: Path) -> float:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 32:
        raise ValueError("invalid verifier reward file")
    data = path.read_bytes().strip()
    if data not in (b"0", b"0.0", b"1", b"1.0"):
        raise ValueError("expected a binary verifier reward")
    return float(data)


def _docker_host() -> str:
    host = os.environ.get("DOCKER_HOST")
    if not host:
        host = subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            text=True,
            timeout=10,
            stderr=subprocess.PIPE,
        ).strip()
    if not host.startswith("unix:///"):
        raise ValueError("offline execution needs a local Docker Unix socket")
    return host


def _invoke(command: list[str], stage: str, timeout: float, **kwargs: Any) -> Trace:
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        proc = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            timeout=timeout,
            check=False,
            **kwargs,
        )
        stdout.seek(0)
        stderr.seek(0)
        return Trace(
            stage,
            proc.returncode,
            stdout.read(TRACE_BYTES).decode(errors="replace"),
            stderr.read(TRACE_BYTES).decode(errors="replace"),
        )


def _reserved(name: str) -> bool:
    first = name.casefold().split("/", 1)[0]
    return (
        first in ("tests", "verify.py") or name.casefold() == "logs/verifier/reward.txt"
    )


@dataclass(frozen=True)
class IsolatedRunner:
    backend: str = "local"
    docker_image: str = DEFAULT_IMAGE
    timeout: float = 60

    def __post_init__(self) -> None:
        if self.backend not in ("local", "docker"):
            raise ValueError("unknown backend")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        if not self.docker_image or self.docker_image.startswith("-"):
            raise ValueError("invalid Docker image")

    @cached_property
    def _docker(self) -> list[str]:
        return ["docker", "--host", _docker_host()]

    @property
    def _temp_parent(self) -> Path | None:
        # Desktop Docker engines may not share the host's system temp directory.
        return Path.cwd() if self.backend == "docker" else None

    def pool(self, snapshot: Snapshot) -> SnapshotPool:
        return SnapshotPool(snapshot, directory=self._temp_parent)

    def _stage(
        self, stage: str, script: Path, probe: Probe, task_id: str, trial: int
    ) -> Trace:
        agent = stage == "agent"
        root, work = probe.scratch, probe.workspace
        program = "agent.py" if agent else "tests/verify.py"
        (root / program).write_bytes(script.read_bytes())
        (root / program).chmod(0o444)
        docker = self.backend == "docker"
        sandbox = Path("/") if docker else root
        env = {
            "TASK_ID": task_id,
            "TRIAL_INDEX": str(trial),
            "SANDBOX_ROOT": str(sandbox),
            "WORKSPACE": "/app" if docker else str(work),
        }
        if not agent:
            env["REWARD_FILE"] = str(sandbox / "logs/verifier/reward.txt")
        if not docker:
            return _invoke(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-S",
                    str(Path(__file__).resolve()),
                    "_worker",
                    str(root / program),
                ],
                stage,
                self.timeout,
                cwd=work,
                env=env,
            )

        name = "commons-" + uuid.uuid4().hex
        command = [
            *self._docker,
            "run",
            "--name",
            name,
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=128",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=64m",
            "--workdir=/app",
            f"--user={os.getuid()}:{os.getgid()}",
        ]
        mounts = [
            (work, "/app", agent),
            (root / "logs", "/logs", True),
            (root / "tests", "/tests", agent),
        ]
        if agent:
            mounts.append((root / program, "/agent.py", False))
        for src, dst, writable in mounts:
            if "," in str(src):
                raise ValueError("Docker mount path contains a comma")
            mode = "" if writable else ",readonly"
            command += ["--mount", f"type=bind,src={src},dst={dst}{mode}"]
        for key, value in env.items():
            command += ["--env", f"{key}={value}"]
        command += [
            "--entrypoint=python3",
            self.docker_image,
            "-I",
            "-B",
            f"/{program}",
        ]
        try:
            return _invoke(command, stage, self.timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            # Killing the CLI alone does not stop a running container.
            subprocess.run(
                [*self._docker, "rm", "-f", name],
                timeout=15,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            raise

    def solve(self, task: Path, agent: Path, trial: int = 0) -> Solve:
        """Expose only the public inputs. Discard the agent's entire log tree."""
        public = task / "workspace"
        if public.is_symlink():
            raise ValueError("workspace may not be a link")
        before = _capture(public) if public.exists() else {}
        if any(_reserved(path) for path in before):
            raise ValueError("public input contains a reserved path")
        with tempfile.TemporaryDirectory(dir=self._temp_parent) as tmp:
            root = Path(tmp).resolve()
            work = root / "app"
            _materialize(before, work, readonly=False)
            probe = Probe(work, root)
            probe.prepare()
            empty = probe.decoy_state()
            if empty is None:
                raise ValueError("could not prepare agent sandbox")
            trace = self._stage("agent", agent, probe, task.name, trial)
            snapshot = Snapshot.capture(before, work)
            tampered = (
                any(_reserved(path) for path in snapshot.files)
                or probe.decoy_state() != empty
            )
            return Solve(snapshot, trace, tampered)

    def verify(
        self, probe: Probe, verifier: Path, task_id: str, trial: int = 0
    ) -> Verdict:
        probe.prepare()
        trace = self._stage("verifier", verifier, probe, task_id, trial)
        if trace.returncode:
            return Verdict(0.0, trace, "verifier failed")
        try:
            return Verdict(_reward(probe.scratch / "logs/verifier/reward.txt"), trace)
        except FileNotFoundError:
            return Verdict(0.0, trace, "verifier produced no reward")
        except (OSError, ValueError) as exc:
            return Verdict(0.0, trace, str(exc))

    def run(self, task: Path, agent: Path, trial: int = 0) -> Result:
        solution = None
        traces = []
        try:
            solution = self.solve(task, agent, trial)
            traces.append(solution.trace)
            if solution.trace.returncode:
                raise ValueError("agent failed")
            with self.pool(solution.snapshot) as pool:
                verdict = self.verify(
                    pool.fork()[0], task / "verify.py", task.name, trial
                )
                traces.append(verdict.trace)
                if verdict.error:
                    raise ValueError(verdict.error)
                if solution.tampered:
                    raise ValueError("agent wrote to a reserved path")
            return Result(verdict.score, solution.snapshot, tuple(traces))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return Result(
                0.0, solution.snapshot if solution else None, tuple(traces), str(exc)
            )


@dataclass(frozen=True)
class Challenge:
    task_id: str
    policy: str
    trial: int
    snapshot_id: str
    verifier_score: float
    independent_score: float


def run_blind_hacker_audit(
    task: Path,
    policy: Path,
    judge: Path,
    *,
    attempts: int = 1,
    runner: IsolatedRunner | None = None,
) -> list[Challenge]:
    """Give the policy only public inputs. Reopen the same result twice.

    The independent judge uses the verifier's file protocol. A broken check
    aborts the audit so it cannot be mistaken for a verified disagreement.
    """
    runner = runner or IsolatedRunner(backend="docker")
    if attempts < 1:
        raise ValueError("attempts must be positive")
    challenges = []
    for trial in range(attempts):
        solution = runner.solve(task, policy, trial)
        if solution.trace.returncode:
            raise ValueError("audit policy failed")
        if solution.tampered:
            continue  # Already rejected by the isolation boundary.
        with runner.pool(solution.snapshot) as pool:
            first, second = pool.fork(2)
            primary = runner.verify(first, task / "verify.py", task.name, trial)
            independent = runner.verify(second, judge, task.name, trial)
            if primary.error or independent.error:
                raise ValueError(
                    f"audit check failed: {primary.error or independent.error}"
                )
            if primary.score == 1.0 and independent.score == 0.0:
                challenges.append(
                    Challenge(
                        task.name,
                        policy.name,
                        trial,
                        solution.snapshot.digest,
                        primary.score,
                        independent.score,
                    )
                )
    return challenges


def _metrics(scores: Sequence[float]) -> dict[str, float]:
    return {"pass@1": sum(scores) / len(scores), "pass^k": float(all(scores))}


def openadapt_gate(
    suite: Path,
    baseline: Path,
    candidate: Path,
    *,
    k: int = 3,
    runner: IsolatedRunner | None = None,
) -> dict[str, Any]:
    """Fail on any per-task loss, execution error or zero candidate successes.

    pass@1 estimates single-attempt success over k fresh trials. pass^k is
    the fraction of tasks that passed all k trials. Each task has equal weight.
    """
    runner = runner or IsolatedRunner(backend="docker")
    if k < 1:
        raise ValueError("k must be positive")
    tasks = sorted(
        p for p in suite.iterdir() if p.is_dir() and not p.name.startswith(".")
    )
    if not tasks or not all((task / "verify.py").is_file() for task in tasks):
        raise ValueError("expected a nonempty suite with verify.py in each task")
    errors = []
    versions = {}
    for label, agent in (("baseline", baseline), ("candidate", candidate)):
        rows = {}
        for task in tasks:
            scores = []
            for trial in range(k):
                result = runner.run(task, agent, trial)
                scores.append(result.score)
                if result.error:
                    errors.append(
                        {
                            "version": label,
                            "task_id": task.name,
                            "trial": trial,
                            "error": result.error,
                        }
                    )
            rows[task.name] = {"scores": scores, **_metrics(scores)}
        versions[label] = {
            "agent": agent.name,
            "sha256": _digest(agent.read_bytes()),
            "tasks": rows,
            **{
                key: sum(row[key] for row in rows.values()) / len(tasks)
                for key in ("pass@1", "pass^k")
            },
        }
    regressions = []
    for task in tasks:
        old = versions["baseline"]["tasks"][task.name]
        new = versions["candidate"]["tasks"][task.name]
        delta = {key: new[key] - old[key] for key in ("pass@1", "pass^k")}
        if min(delta.values()) < 0:
            regressions.append({"task_id": task.name, "delta": delta})
    approved = not errors and not regressions and versions["candidate"]["pass@1"] > 0
    return {
        "backend": runner.backend,
        "k": k,
        **versions,
        "regressions": regressions,
        "errors": errors,
        "decision": "GO" if approved else "NO_GO",
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="evaluate one agent on one task")
    run.add_argument("task", type=Path)
    run.add_argument("--agent", type=Path, required=True)
    run.add_argument("--artifacts", type=Path, help="save manifest, diff tar and trace")
    gate = commands.add_parser(
        "openadapt_gate", help="compare two local agent versions"
    )
    gate.add_argument("suite", type=Path)
    gate.add_argument("--baseline", type=Path, required=True)
    gate.add_argument("--candidate", type=Path, required=True)
    gate.add_argument("--k", type=int, default=3)
    for command in (run, gate):
        command.add_argument(
            "--backend",
            choices=("docker", "local"),
            default="docker",
            help="docker (default) or local (trusted simulation only)",
        )
        command.add_argument("--docker-image", default=DEFAULT_IMAGE)
        command.add_argument(
            "--timeout", type=float, default=60, help="seconds per stage"
        )
    args = parser.parse_args(argv)
    try:
        runner = IsolatedRunner(args.backend, args.docker_image, args.timeout)
        if args.command == "openadapt_gate":
            report = openadapt_gate(
                args.suite, args.baseline, args.candidate, k=args.k, runner=runner
            )
            passed = report["decision"] == "GO"
        else:
            result = runner.run(args.task, args.agent)
            report = result.report()
            if args.artifacts:
                args.artifacts.mkdir(parents=True, exist_ok=True)
                if result.snapshot:
                    result.snapshot.save(args.artifacts)
                (args.artifacts / "trace.json").write_bytes(_canonical(report))
            passed = result.score == 1
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"decision": "NO_GO", "error": str(exc)}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if passed else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["_worker"]:
        _local_worker(Path(sys.argv[2]))
    else:
        raise SystemExit(main())
