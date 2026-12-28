#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6.0", "cryptography>=42.0"]
# ///
"""Audit Harbor tasks, export Commons tasks to Harbor, and score both in `verifiers`.

Audit an unmodified Harbor task (instruction.md, task.toml, environment/, tests/test.sh):
- the untouched environment must score below 1,
- the task's own solution/solve.sh must score 1,
- the solved state with its output deleted, emptied, or overwritten must score below 1,
- any scripts in wrong_states/*.sh (optional, not part of Harbor) must score below 1.
Every state starts from a new container. The task directory is never written to.

Usage:
    uv run scripts/commons_harbor.py audit path/to/harbor-tasks
    uv run scripts/commons_harbor.py export commons/fixtures/track1a_calc_app_tested out/calc
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import commons_ci_gate as gate  # noqa: E402
import commons_harbor_runner as runner  # noqa: E402

GateError = gate.GateError

PASS_REWARD = 1.0
MAX_SINGLE_FILE_CHECKS = 10
ARTIFACTS_DIR = "/logs/artifacts"
REWARD_JSON = "/logs/verifier/reward.json"
REWARD_TXT = "/logs/verifier/reward.txt"
OVERWRITE_TEXT = "openadapt planted wrong state"

# Shell commands applied to the files the solution wrote, given as "$@".
MUTATIONS = {
    "delete": 'rm -f -- "$@"',
    "empty": 'for f in "$@"; do : > "$f"; done',
    "overwrite": f'for f in "$@"; do echo "{OVERWRITE_TEXT}" > "$f"; done',
}

# Commands the local backend refuses, because they would change the host.
HOST_CHANGING = re.compile(
    r"^[^#\n]*?\b(apt-get|apt|apk|yum|dnf|brew|pip3?|uvx?|npm|curl|wget|sudo|docker|service|systemctl)\b",
    re.MULTILINE,
)


# ---------------------------------------------------------------------------
# Loading Harbor tasks
# ---------------------------------------------------------------------------


@dataclass
class HarborTask:
    """One single-step Harbor task on disk."""

    path: Path
    config: dict[str, Any]

    @property
    def name(self) -> str:
        return str(self.section("task").get("name") or self.path.name)

    def section(self, name: str) -> dict[str, Any]:
        value = self.config.get(name) or {}
        if not isinstance(value, dict):
            raise GateError(f"{self.path}/task.toml: [{name}] must be a table")
        return value

    def env(self, name: str) -> dict[str, str]:
        """Literal environment variables. Host variables are never passed to a task."""
        out: dict[str, str] = {}
        for key, raw in (self.section(name).get("env") or {}).items():
            match = re.fullmatch(r"\$\{\w+(?::-(.*))?\}", str(raw))
            if match and match.group(1) is None:
                raise GateError(
                    f"{self.path}/task.toml: [{name}.env] {key} needs a host variable, "
                    "and the audit does not share host variables with tasks"
                )
            out[key] = match.group(1) if match else str(raw)
        return out

    def timeout(
        self, name: str, key: str = "timeout_sec", default: float = 600
    ) -> float:
        return float(self.section(name).get(key) or default)


def discover_harbor_tasks(root: Path) -> list[Path]:
    """Find every directory at or below `root` that holds a task.toml."""
    found: list[Path] = []
    for base, dirs, files in os.walk(root):
        dirs.sort()
        if gate.HARBOR_MARKER in files:
            found.append(Path(base))
            dirs.clear()
    return found


def load_harbor_task(task_dir: Path) -> HarborTask:
    """Read a Harbor task, and refuse any feature this audit does not run faithfully."""
    toml_path = task_dir / gate.HARBOR_MARKER
    if not toml_path.is_file():
        raise GateError(f"Not a Harbor task (no task.toml): {task_dir}")
    try:
        config = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise GateError(f"{toml_path}: invalid TOML: {exc}") from exc
    task = HarborTask(task_dir, config)
    environment, verifier = task.section("environment"), task.section("verifier")

    unsupported = {
        "multi-step tasks ([[steps]])": bool(config.get("steps")),
        "a separate verifier environment": verifier.get("environment_mode")
        == "separate"
        or bool(verifier.get("environment")),
        "[[verifier.collect]]": bool(verifier.get("collect")),
        "Windows containers": str(environment.get("os", "linux")).lower() != "linux",
        "GPUs or TPUs": bool(environment.get("gpus") or environment.get("tpu")),
        "MCP servers": bool(environment.get("mcp_servers")),
        "health checks": bool(environment.get("healthcheck")),
        "network allowlists": "allowlist"
        in (
            environment.get("network_mode"),
            verifier.get("network_mode"),
            task.section("agent").get("network_mode"),
        ),
        "Docker Compose": any(
            (task_dir / "environment" / f"docker-compose.{ext}").is_file()
            for ext in ("yaml", "yml")
        ),
    }
    used = [name for name, present in unsupported.items() if present]
    if used:
        raise GateError(f"{task_dir}: this audit does not support {', '.join(used)}")

    for rel in ("instruction.md", "tests/test.sh"):
        if not (task_dir / rel).is_file():
            raise GateError(f"{task_dir}: Harbor task is missing {rel}")
    if not (task_dir / "environment" / "Dockerfile").is_file() and not environment.get(
        "docker_image"
    ):
        raise GateError(
            f"{task_dir}: needs environment/Dockerfile or [environment].docker_image"
        )
    return task


# ---------------------------------------------------------------------------
# Sandboxes
# ---------------------------------------------------------------------------


class Sandbox(Protocol):
    """A fresh copy of a task's environment. Paths are the paths inside the task."""

    workdir: str

    def put(self, source: Path, dest: str) -> None: ...
    def run(
        self,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: float = 600,
    ) -> tuple[int, str]: ...
    def tar(self, path: str) -> bytes | None: ...
    def close(self) -> None: ...


def _docker(*args: str, timeout: float = 120) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["docker", *args], capture_output=True, check=False, timeout=timeout
    )


def _docker_ok(*args: str, timeout: float = 120) -> str:
    proc = _docker(*args, timeout=timeout)
    if proc.returncode != 0:
        detail = proc.stderr.decode(errors="replace").strip()[-1500:]
        raise GateError(f"docker {args[0]} failed: {detail}")
    return proc.stdout.decode(errors="replace").strip()


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return _docker("info", timeout=20).returncode == 0
    except subprocess.TimeoutExpired:
        return False


class DockerSandbox:
    """One container. Files are copied in and out, and nothing is mounted from the host."""

    def __init__(self, task: HarborTask, image: str) -> None:
        environment = task.section("environment")
        self.workdir = str(
            environment.get("workdir")
            or _docker_ok("image", "inspect", "-f", "{{.Config.WorkingDir}}", image)
            or "/"
        )
        offline = (
            environment.get("network_mode") == "no-network"
            or environment.get("allow_internet") is False
        )
        args = ["run", "--detach", "--init", "--pids-limit=2048"]
        args += ["--label", "openadapt-harbor-audit=1", "--workdir", self.workdir]
        args += ["--network", "none" if offline else "bridge"]
        if environment.get("cpus"):
            available = float(_docker_ok("info", "-f", "{{.NCPU}}"))
            args += ["--cpus", str(min(float(environment["cpus"]), available))]
        if environment.get("memory_mb"):
            args += ["--memory", f"{int(environment['memory_mb'])}m"]
        for key, value in task.env("environment").items():
            args += ["--env", f"{key}={value}"]
        self.container = _docker_ok(*args, image, "sh", "-c", "sleep 86400")

    def put(self, source: Path, dest: str) -> None:
        self.run(["mkdir", "-p", dest], user="0")
        _docker_ok("cp", f"{source}/.", f"{self.container}:{dest}")

    def run(
        self,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: float = 600,
    ) -> tuple[int, str]:
        args = ["exec", "--workdir", self.workdir]
        if user is not None:
            args += ["--user", user]
        for key, value in (env or {}).items():
            args += ["--env", f"{key}={value}"]
        try:
            proc = _docker(*args, self.container, *argv, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {timeout:.0f} s"
        return proc.returncode, (proc.stdout + proc.stderr).decode(errors="replace")

    def tar(self, path: str) -> bytes | None:
        proc = _docker("cp", f"{self.container}:{path}", "-")
        return proc.stdout if proc.returncode == 0 else None

    def close(self) -> None:
        _docker("rm", "--force", "--volumes", self.container)


class LocalSandbox:
    """A temporary folder on this machine. It is not isolated from the machine.

    Harbor scripts use absolute paths such as /app and /tests. This backend copies them and
    rewrites those paths in the copies, so it does not run the task exactly as written.
    """

    def __init__(self, task: HarborTask, image: str) -> None:
        del image
        if any(task.section(name).get("user") for name in ("agent", "verifier")):
            raise GateError(f"{task.path}: the local backend cannot switch users")
        for script in sorted(task.path.rglob("*.sh")):
            match = HOST_CHANGING.search(script.read_text(encoding="utf-8"))
            if match:
                raise GateError(
                    f"{script}: runs {match.group(1)!r}, which would change this machine. "
                    "Use the docker backend."
                )
        self.folder = Path(tempfile.mkdtemp(prefix="oa_harbor_")).resolve()
        try:
            self.env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": str(self.folder / "home"),
                "TMPDIR": str(self.folder / "tmp"),
                **task.env("environment"),
            }
            for name in ("home", "tmp"):
                (self.folder / name).mkdir()
            self._build(task)
        except BaseException:
            self.close()
            raise

    def _build(self, task: HarborTask) -> None:
        """Apply a Dockerfile that uses only FROM, WORKDIR, COPY, and LABEL."""
        dockerfile = task.path / "environment" / "Dockerfile"
        if not dockerfile.is_file():
            raise GateError(f"{task.path}: the local backend needs a Dockerfile")
        self.workdir = "/"
        for line in dockerfile.read_text(encoding="utf-8").splitlines():
            words = shlex.split(line, comments=True)
            if not words or words[0].upper() in ("FROM", "LABEL"):
                continue
            if words[0].upper() == "WORKDIR" and len(words) == 2:
                self.workdir = words[1]
                self._host(self.workdir).mkdir(parents=True, exist_ok=True)
            elif words[0].upper() == "COPY" and len(words) == 3:
                source = (dockerfile.parent / words[1]).resolve()
                source.relative_to(dockerfile.parent.resolve())
                dest = self._host(words[2])
                if source.is_dir():
                    shutil.copytree(source, dest, dirs_exist_ok=True)
                else:
                    if words[2].endswith("/"):
                        dest /= source.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, dest)
            else:
                raise GateError(
                    f"{dockerfile}: the local backend cannot run {words[0]!r}. "
                    "Use the docker backend."
                )
        self.workdir = str(task.section("environment").get("workdir") or self.workdir)
        if self.workdir == "/":
            raise GateError(f"{task.path}: the local backend needs a WORKDIR")
        self._host(self.workdir).mkdir(parents=True, exist_ok=True)

    def _host(self, path: str) -> Path:
        return self.folder / "root" / path.lstrip("/")

    def _rewrite(self, text: str) -> str:
        roots = {"/logs", "/tests", "/solution", "/wrong_states", self.workdir}
        names = "|".join(re.escape(r) for r in sorted(roots, key=len, reverse=True))
        return re.sub(
            rf"(?<![\w./}}-])({names})(?![\w.-])",
            lambda match: str(self._host(match.group(1))),
            text,
        )

    def put(self, source: Path, dest: str) -> None:
        host = self._host(dest)
        shutil.copytree(source, host, symlinks=True, dirs_exist_ok=True)
        if dest == self.workdir:
            return  # Task data, not scripts.
        for path in host.rglob("*"):
            if path.is_file() and path.suffix in (".sh", ".py"):
                path.write_text(
                    self._rewrite(path.read_text(encoding="utf-8")), encoding="utf-8"
                )

    def run(
        self,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: float = 600,
    ) -> tuple[int, str]:
        del user
        proc = subprocess.Popen(
            [self._rewrite(arg) for arg in argv],
            cwd=self._host(self.workdir),
            env={**self.env, **(env or {})},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            return 124, f"timed out after {timeout:.0f} s"
        return proc.returncode, out.decode(errors="replace")

    def tar(self, path: str) -> bytes | None:
        host = self._host(path)
        if not host.exists():
            return None
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            archive.add(host, arcname=host.name)
        return buffer.getvalue()

    def close(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


# ---------------------------------------------------------------------------
# Running tests/test.sh
# ---------------------------------------------------------------------------


def _open_sandbox(task: HarborTask, image: str, backend: str) -> Sandbox:
    box: Sandbox = (
        DockerSandbox(task, image) if backend == "docker" else LocalSandbox(task, image)
    )
    try:
        code, out = box.run(
            [
                "sh",
                "-c",
                f"mkdir -p /logs/verifier /logs/agent {ARTIFACTS_DIR} && "
                f"chmod 777 /logs/verifier /logs/agent {ARTIFACTS_DIR}",
            ],
            user="0",
        )
        if code != 0:
            raise GateError(f"{task.path}: could not prepare /logs: {out.strip()}")
    except BaseException:
        box.close()
        raise
    return box


def _run_script(
    box: Sandbox, script: str, *, env: dict[str, str], user: Any, timeout: float
) -> tuple[int, str]:
    """Run a task script the way Harbor does: executable, by absolute path."""
    box.run(["chmod", "+x", script], user="0")
    return box.run(
        [script], env=env, user=None if user is None else str(user), timeout=timeout
    )


def _read_file(box: Sandbox, path: str) -> str | None:
    data = box.tar(path)
    if data is None:
        return None
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive:
            handle = archive.extractfile(member) if member.isfile() else None
            if handle is not None:
                return handle.read().decode("utf-8", errors="replace")
    return None


def parse_reward(reward_json: str | None, reward_txt: str | None) -> float:
    """Read a reward by Harbor's rules: reward.json wins, and no reward is an error."""
    if reward_json is not None:
        try:
            data = json.loads(reward_json)
        except json.JSONDecodeError as exc:
            raise GateError(f"reward.json is not valid JSON: {exc}") from exc
        values = data if isinstance(data, dict) else {"reward": data}
        if "reward" in values:
            value = values["reward"]
        elif len(values) == 1:
            (value,) = values.values()
        else:
            raise GateError(f"reward.json has no 'reward' key: {sorted(values)}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise GateError(f"reward.json holds a non-numeric reward: {value!r}")
    elif reward_txt is not None:
        try:
            value = float(reward_txt)
        except ValueError as exc:
            raise GateError(f"reward.txt is not a number: {reward_txt!r}") from exc
    else:
        raise GateError("test.sh wrote no /logs/verifier/reward.txt or reward.json")
    if not math.isfinite(value):
        raise GateError(f"reward is not finite: {value!r}")
    return float(value)


def run_tests(task: HarborTask, box: Sandbox) -> float:
    """Upload tests/, run test.sh, and return its reward."""
    box.run(["rm", "-rf", "/tests", REWARD_JSON, REWARD_TXT], user="0")
    box.put(task.path / "tests", "/tests")
    code, out = _run_script(
        box,
        "/tests/test.sh",
        env=task.env("verifier"),
        user=task.section("verifier").get("user"),
        timeout=task.timeout("verifier"),
    )
    if code == 124 and out.startswith("timed out"):
        raise GateError(f"test.sh {out}")
    try:
        return parse_reward(_read_file(box, REWARD_JSON), _read_file(box, REWARD_TXT))
    except GateError as exc:
        raise GateError(f"{exc} (exit {code}; output: {out.strip()[-300:]!r})") from exc


def _hash_files(box: Sandbox) -> dict[str, str]:
    """Hash every regular file in the working directory and the artifacts directory."""
    if box.workdir == "/":
        raise GateError("the image has no WORKDIR, so the solution's files are unknown")
    hashes: dict[str, str] = {}
    for root in (box.workdir, ARTIFACTS_DIR):
        data = box.tar(root)
        if data is None:
            continue
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            for member in archive:
                handle = archive.extractfile(member) if member.isreg() else None
                if handle is not None:
                    rel = member.name.partition("/")[2]
                    hashes[f"{root}/{rel}"] = hashlib.sha256(handle.read()).hexdigest()
    return hashes


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


@dataclass
class StateResult:
    """The reward test.sh gave one planted state."""

    name: str
    reward: float | None = None
    error: str | None = None
    # A state that is certainly wrong fails the audit. Others only produce a warning.
    certain: bool = True
    changed: dict[str, str] = field(default_factory=dict)

    @property
    def rejected(self) -> bool:
        return self.reward is not None and self.reward < PASS_REWARD

    def as_dict(self) -> dict[str, Any]:
        return {"state": self.name, "reward": self.reward, "error": self.error}


def _solve(task: HarborTask, box: Sandbox) -> None:
    box.put(task.path / "solution", "/solution")
    code, out = _run_script(
        box,
        "/solution/solve.sh",
        env=task.env("solution"),
        user=task.section("agent").get("user"),
        timeout=task.timeout("agent"),
    )
    if code != 0:
        raise GateError(f"solution/solve.sh exited {code}: {out.strip()[-300:]}")


def audit_harbor_task(
    task_dir: Path, *, backend: str = "docker", jobs: int = 4
) -> dict[str, Any]:
    """Check that a Harbor task's tests/test.sh accepts its solution and rejects wrong states."""
    if backend not in ("docker", "local"):
        raise GateError(f"Unknown Harbor backend: {backend!r}")
    task = load_harbor_task(task_dir)
    if not (task_dir / "solution" / "solve.sh").is_file():
        raise GateError(
            f"{task_dir}: no solution/solve.sh, so the audit cannot check that correct "
            "work passes"
        )
    if backend == "docker" and not docker_available():
        raise GateError(
            "Docker is not running. Harbor tests use absolute paths and must run in a "
            "container. Start Docker, or choose the local backend for a task you trust."
        )

    image, built = "", False
    if backend == "docker":
        image = str(task.section("environment").get("docker_image") or "")
        if image:
            if _docker("image", "inspect", image).returncode != 0:
                _docker_ok("pull", "--quiet", image, timeout=1800)
        else:
            image, built = f"openadapt-harbor-audit:{uuid4().hex[:12]}", True
            _docker_ok(
                "build", "--quiet", "--tag", image, str(task_dir / "environment"),
                timeout=task.timeout("environment", "build_timeout_sec"),
            )  # fmt: skip

    def grade(
        name: str, prepare: Callable[[Sandbox, StateResult], None], certain: bool = True
    ) -> StateResult:
        result = StateResult(name, certain=certain)
        try:
            box = _open_sandbox(task, image, backend)
            try:
                prepare(box, result)
                result.reward = run_tests(task, box)
            finally:
                box.close()
        except (GateError, subprocess.TimeoutExpired) as exc:
            result.error = str(exc)
        return result

    def untouched(box: Sandbox, result: StateResult) -> None:
        del box, result

    def solved(box: Sandbox, result: StateResult) -> None:
        before = _hash_files(box)
        _solve(task, box)
        after = _hash_files(box)
        result.changed = {p: h for p, h in after.items() if before.get(p) != h}

    def mutated(kind: str, paths: list[str]) -> Callable[[Sandbox, StateResult], None]:
        def prepare(box: Sandbox, result: StateResult) -> None:
            del result
            _solve(task, box)
            for start in range(0, len(paths), 200):
                code, out = box.run(
                    ["sh", "-c", MUTATIONS[kind], "sh", *paths[start : start + 200]],
                    user="0",
                )
                if code != 0:
                    raise GateError(f"could not {kind} the output: {out.strip()}")

        return prepare

    def scripted(script: Path) -> Callable[[Sandbox, StateResult], None]:
        def prepare(box: Sandbox, result: StateResult) -> None:
            del result
            box.put(script.parent, "/wrong_states")
            code, out = _run_script(
                box, f"/wrong_states/{script.name}", env={}, user="0", timeout=600
            )
            if code != 0:
                raise GateError(f"{script.name} exited {code}: {out.strip()[-300:]}")

        return prepare

    warnings: list[str] = []
    try:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            first = [
                pool.submit(grade, "untouched", untouched),
                pool.submit(grade, "solved", solved),
            ]
            first += [
                pool.submit(grade, f"wrong_states/{script.name}", scripted(script))
                for script in sorted((task_dir / "wrong_states").glob("*.sh"))
            ]
            baseline, reference, *planted = [job.result() for job in first]

            paths = sorted(reference.changed)
            second = []
            if reference.reward is not None and paths:
                empty = hashlib.sha256(b"").hexdigest()
                for kind in MUTATIONS:
                    # Emptying files that are already empty changes nothing.
                    if kind == "empty" and set(reference.changed.values()) == {empty}:
                        continue
                    name = f"solved, then {kind} all {len(paths)} output file(s)"
                    second.append(pool.submit(grade, name, mutated(kind, paths)))
                if len(paths) > 1:
                    second += [
                        pool.submit(
                            grade,
                            f"solved, then overwrite only {path}",
                            mutated("overwrite", [path]),
                            certain=False,
                        )
                        for path in paths[:MAX_SINGLE_FILE_CHECKS]
                    ]
                if len(paths) > MAX_SINGLE_FILE_CHECKS:
                    warnings.append(
                        f"only {MAX_SINGLE_FILE_CHECKS} of {len(paths)} output files "
                        "were checked one at a time"
                    )
            elif reference.reward is not None:
                warnings.append(
                    f"the solution changed no file in the working directory or "
                    f"{ARTIFACTS_DIR}, so no wrong state was made from it"
                )
            planted += [job.result() for job in second]
    finally:
        if built:
            _docker("rmi", "--force", image)

    problems: list[str] = []
    if reference.error:
        problems.append(f"solution was not graded: {reference.error}")
    elif reference.reward is not None and reference.reward < PASS_REWARD:
        problems.append(
            f"test.sh rejected the task's own solution ({reference.reward})"
        )
    wrong = [baseline, *planted]
    for state in wrong:
        if state.rejected:
            continue
        what = (
            f"no reward for {state.name!r}: {state.error}"
            if state.error
            else f"test.sh accepted a wrong state: {state.name!r} scored {state.reward}"
        )
        if state.certain:
            problems.append(what)
        else:
            warnings.append(f"needs a person to check: {what}")

    result: dict[str, Any] = {
        "submission": str(task_dir),
        "track": "harbor",
        "task_id": task.name,
        "app": "harbor",
        "maturity_tier": "not applicable",
        "passed": not problems,
        "outcome_kind": "pass" if not problems else "grader_defect",
        "execution_backend": "docker" if backend == "docker" else "local-path-rewrite",
        "reference_reward": reference.reward,
        "untouched_reward": baseline.reward,
        "wrong_states_checked": len(wrong),
        "wrong_state_rejected": all(s.rejected for s in wrong if s.certain),
        "states": [state.as_dict() for state in (reference, *wrong)],
        "warnings": warnings,
    }
    if problems:
        result["error"] = "; ".join(problems)
    return result


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

# Debian packages for the Track 1A apps that a Dockerfile can install.
APP_PACKAGES = {
    "libreoffice-calc": "libreoffice-calc",
    "libreoffice-writer": "libreoffice-writer",
    "gimp": "gimp",
    "inkscape": "inkscape",
}
BASE_IMAGE = "python:3.12-slim-bookworm"

TEST_SH = """#!/bin/bash
# Exported from OpenAdapt Commons. Needs only python3.
# Python looks for modules in the current directory, so leave the agent's folder first.
cd /tests || exit 1
exec python3 -I -B /tests/commons_verify.py --workspace /app --reward-file /logs/verifier/reward.txt
"""


def _replace_app_sh(source: str) -> str:
    return (
        "#!/bin/bash\nset -euo pipefail\n"
        f"find /app -mindepth 1 -delete\ncp -R {source}/. /app/\n"
    )


def _write_script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def _export_states_1a(
    task_dir: Path, out: Path, seed: int | None
) -> tuple[int, list[str]]:
    """Write the starting, solved, and wrong workspaces of a Track 1A task."""
    env, fixture_mod, _spec = gate.load_track_1a_env(task_dir)
    seed = env.seeds[0] if seed is None else seed
    if env._policy is None:
        raise GateError(
            f"{task_dir}: fixture.py has no policy() to export as the solution"
        )
    notes: list[str] = []

    def save(dest: Path) -> None:
        sandbox = getattr(env._target, "sandbox", None)
        if not isinstance(getattr(sandbox, "name", None), str):
            raise GateError(
                f"{task_dir}: cannot export. The target must keep its files in a "
                "TemporaryDirectory named `sandbox`."
            )
        shutil.copytree(sandbox.name, dest, symlinks=True)

    with env:
        observation, info = env.reset(seed=seed)
        save(out / "environment" / "workspace")
        for _ in range(env.max_steps):
            observation, done, info = env._target.act(env._policy(observation, info))
            if done:
                break
        save(out / "solution" / "workspace")

        # The planted mistakes are written for the first seed only.
        if seed != env.seeds[0]:
            notes.append(
                "wrong_states/ left out: planted mistakes exist for the first seed"
            )
            return seed, notes
        actions = list(getattr(fixture_mod, "WRONG_ACTIONS", None) or [])
        if not actions and hasattr(fixture_mod, "WRONG_ACTION"):
            actions = [fixture_mod.WRONG_ACTION]
        plants: list[Callable[[], Any]] = [
            lambda action=action: env._target.act(action) for action in actions
        ]
        if not plants and callable(getattr(fixture_mod, "plant_wrong_state", None)):
            plants = [lambda: fixture_mod.plant_wrong_state(env._target)]
        for number, plant in enumerate(plants, start=1):
            env.reset(seed=seed)
            plant()
            save(out / "wrong_states" / f"{number:02d}")
    return seed, notes


def export_harbor_task(
    task_dir: Path,
    out_dir: Path,
    *,
    seed: int | None = None,
    install_app: bool = True,
    base_image: str = BASE_IMAGE,
) -> dict[str, Any]:
    """Write a Commons task (Track 1A, 1B, or Red-Team) as a Harbor task directory.

    The task must pass the Commons gate first. A Red-Team submission is exported as its
    target task graded by the hardened verifier.
    """
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir())):
        raise GateError(f"Export directory is not empty: {out_dir}")
    checked = gate.validate_submission(task_dir, resets=1)
    track = checked["track"]
    if track == "harbor":
        raise GateError(f"{task_dir} is already a Harbor task")

    source, verify_py = task_dir, task_dir / "verify.py"
    marker = {"1a": "env.yaml", "1b": "byol_task.yaml", "red-team": "redteam.yaml"}[
        track
    ]
    spec = gate.yaml.safe_load((task_dir / marker).read_text(encoding="utf-8"))
    task_id = spec["id"]
    if track == "red-team":
        source = gate.REPO_ROOT / spec["target_task"]
        verify_py = task_dir / "hardened_verify.py"
        spec = gate.yaml.safe_load((source / "env.yaml").read_text(encoding="utf-8"))

    tests = out_dir / "tests"
    (tests / "commons_task").mkdir(parents=True)
    (tests / "commons_task" / "__init__.py").write_text("", encoding="utf-8")
    shutil.copy2(verify_py, tests / "commons_task" / "verify.py")
    shutil.copy2(runner.__file__, tests / "commons_verify.py")
    _write_script(tests / "test.sh", TEST_SH)
    config: dict[str, Any] = {
        "track": "1b" if track == "1b" else "1a",
        "verifier": spec["verifier"],
        "goal": spec.get("goal", {}),
    }
    notes: list[str] = []

    if track == "1b":
        start, solved, wrong = (
            task_dir / spec[key]
            for key in ("starting_file", "expected_output_file", "wrong_output_file")
        )
        # Edit in place unless the finished file has another format.
        output = start.name if start.suffix == solved.suffix else solved.name
        for folder, file, name in (
            (out_dir / "environment" / "workspace", start, start.name),
            (tests / "starting_file", start, start.name),
            (out_dir / "solution" / "workspace", solved, output),
            (out_dir / "wrong_states" / "01", wrong, output),
        ):
            folder.mkdir(parents=True)
            shutil.copy2(file, folder / name)
        config |= {"starting_file": start.name, "output_file": output}
        notes.append(f"{spec['app']} is not installed: bring your own license")
        closing = f"Save the finished file as `/app/{output}`."
    else:
        shutil.copy2(source / "fixture.py", tests / "commons_task" / "fixture.py")
        seed, notes = _export_states_1a(source, out_dir, seed)
        config |= {"target": spec["target"], "seed": seed}
        closing = "Leave the finished files in `/app`."

    workspace = out_dir / "environment" / "workspace"
    names = sorted(
        p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file()
    )
    (tests / "commons_task.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )
    listing = "\n".join(f"- `/app/{name}`" for name in names)
    (out_dir / "instruction.md").write_text(
        f"{spec['instruction'].strip()}\n\nFiles:\n\n{listing}\n\n{closing}\n",
        encoding="utf-8",
    )
    _write_script(
        out_dir / "solution" / "solve.sh", _replace_app_sh("/solution/workspace")
    )
    for folder in sorted((out_dir / "wrong_states").glob("*/")):
        _write_script(
            folder.parent / f"{folder.name}.sh",
            _replace_app_sh(f"/wrong_states/{folder.name}"),
        )

    package = APP_PACKAGES.get(spec["app"]) if track != "1b" else None
    install = ""
    if package and install_app:
        install = (
            "RUN apt-get update \\\n"
            f"    && apt-get install -y --no-install-recommends {package} \\\n"
            "    && rm -rf /var/lib/apt/lists/*\n"
        )
    elif track != "1b":
        notes.append(f"{spec['app']} is not installed in the image")
    (out_dir / "environment" / "Dockerfile").write_text(
        f"FROM {base_image}\n{install}WORKDIR /app\nCOPY workspace/ /app/\n",
        encoding="utf-8",
    )

    def toml(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    slug = re.sub(r"[^a-z0-9]+", "-", task_id.lower()).strip("-")
    (out_dir / "task.toml").write_text(
        f"""schema_version = "1.4"

[task]
name = {toml(f"openadapt-commons/{slug}")}
description = {toml(" ".join(spec["instruction"].split()))}
keywords = ["openadapt-commons", {toml(spec["app"])}]

[metadata]
commons_task_id = {toml(task_id)}
commons_track = {toml(track)}
commons_maturity_tier = {toml(checked["maturity_tier"])}

[agent]
timeout_sec = 1800.0

[verifier]
timeout_sec = 600.0

[environment]
build_timeout_sec = 1800.0
cpus = 1
memory_mb = 2048
storage_mb = 10240
""",
        encoding="utf-8",
    )
    return {"task_id": task_id, "track": track, "out": str(out_dir), "notes": notes}


# ---------------------------------------------------------------------------
# Prime Intellect `verifiers`
# ---------------------------------------------------------------------------


def _last_text(completion: Any) -> str:
    """Return the text of a completion given as a string or a list of chat messages."""
    if isinstance(completion, str):
        return completion
    if not completion:
        return ""
    message = completion[-1]
    content = (
        message.get("content")
        if isinstance(message, dict)
        else getattr(message, "content", "")
    )
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return str(content or "")


def _parse_actions(text: str) -> list[Any] | None:
    """Read one JSON action, or a list of them, from a reply. Allows a code fence."""
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    try:
        value = json.loads(fenced.group(1) if fenced else text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, list) else [value]


class PrimeVerifiersRubric:
    """Score a Commons or Harbor task with Prime Intellect's `verifiers` library.

    A rollout is graded in one of two ways:
    - from its finished files, when `info["workspace"]` or `state["workspace"]` is a folder
      on this machine (Track 1A, Track 1B, and Harbor tasks),
    - from its last message, read as a JSON action for the task's fixture (Track 1A only).

    `verifiers` 0.1.x: `to_rubric()` returns a `verifiers.Rubric`.
    `verifiers` 0.5.x has no Rubric: `to_v1_task()` returns a `verifiers.v1.Task` that
    reads the workspace from `trace.info`.

    Grading a Harbor task in Docker builds one image, tagged `openadapt-harbor-rubric`, and
    keeps it for the next rollout.

    `score_rollout(state)` fills in `reward` and `metrics` without the library.
    """

    def __init__(
        self, task_dir: Path | str, *, seed: int | None = None, backend: str = "docker"
    ) -> None:
        self.task_dir = Path(task_dir)
        self.backend = backend
        self.track = gate.detect_track(self.task_dir)
        self._image: str | None = None
        if self.track == "harbor":
            self.harbor = load_harbor_task(self.task_dir)
            self.instruction = (self.task_dir / "instruction.md").read_text("utf-8")
            self.seed = None
        elif self.track == "1a":
            env, _, spec = gate.load_track_1a_env(self.task_dir)
            self.instruction = spec["instruction"]
            self.seed = env.seeds[0] if seed is None else seed
        elif self.track == "1b":
            self.spec = gate.yaml.safe_load(
                (self.task_dir / "byol_task.yaml").read_text(encoding="utf-8")
            )
            self.instruction = self.spec["instruction"]
            self.seed = None
        else:
            raise GateError("Export a Red-Team task to Harbor before scoring it")

    # Grading ---------------------------------------------------------------

    def score_workspace(
        self, workspace: Path | str, *, seed: int | None = None
    ) -> tuple[str, float]:
        """Grade a folder of finished files. Returns (outcome, reward)."""
        folder = Path(workspace)
        if not folder.is_dir():
            raise GateError(f"Workspace is not a folder: {folder}")
        if self.track == "harbor":
            return self._score_harbor(folder)
        if self.track == "1b":
            gate.check_verifier_has_no_mocks(self.task_dir / "verify.py")
            verify = gate._load_python_module(self.task_dir / "verify.py")
            start = self.task_dir / self.spec["starting_file"]
            solved = Path(self.spec["expected_output_file"])
            output = start.name if start.suffix == solved.suffix else solved.name
            return runner.grade_files(
                verify.VERIFIERS[self.spec["verifier"]],
                before=start,
                after=folder / output,
                goal=self.spec.get("goal", {}),
            )
        env, _, _ = gate.load_track_1a_env(self.task_dir)
        return runner.grade_target(
            env._target,
            env._verify,
            seed=self.seed if seed is None else seed,
            goal=env._goal,
            workspace=folder,
        )

    def _score_harbor(self, folder: Path) -> tuple[str, float]:
        if self.backend == "docker" and self._image is None:
            image = self.harbor.section("environment").get("docker_image")
            if not image:
                digest = hashlib.sha256(str(self.task_dir.resolve()).encode())
                image = f"openadapt-harbor-rubric:{digest.hexdigest()[:12]}"
                _docker_ok(
                    "build", "--quiet", "--tag", image,
                    str(self.task_dir / "environment"),
                    timeout=self.harbor.timeout("environment", "build_timeout_sec"),
                )  # fmt: skip
            self._image = str(image)
        box = _open_sandbox(self.harbor, self._image or "", self.backend)
        try:
            code, out = box.run(
                ["find", box.workdir, "-mindepth", "1", "-delete"], user="0"
            )
            if code != 0:
                raise GateError(f"could not clear {box.workdir}: {out.strip()}")
            box.put(folder, box.workdir)
            reward = run_tests(self.harbor, box)
        finally:
            box.close()
        return ("verified" if reward >= PASS_REWARD else "wrong_effect"), reward

    def score_completion(
        self, completion: Any, *, seed: int | None = None
    ) -> tuple[str, float]:
        """Grade the last message as a JSON action. Returns (outcome, reward)."""
        if self.track != "1a":
            raise GateError(
                f"A {self.track} task is graded from files. Set info['workspace']."
            )
        actions = _parse_actions(_last_text(completion))
        if not actions:
            return "unparseable_action", 0.0
        env, _, _ = gate.load_track_1a_env(self.task_dir)
        with env:
            env.reset(seed=self.seed if seed is None else seed)
            for action in actions[: env.max_steps]:
                try:
                    _, reward, terminated, truncated, info = env.step(action)
                except (KeyError, TypeError, ValueError, AttributeError) as exc:
                    return f"invalid_action: {type(exc).__name__}", 0.0
                if terminated or truncated:
                    return runner._to_reward(str(info.get("outcome")), reward)
        return "unfinished", 0.0

    def score_state(self, state: dict[str, Any]) -> tuple[str, float]:
        """Grade a `verifiers` 0.1.x rollout state."""
        info = state.get("info") or {}
        seed = info.get("seed")
        workspace = state.get("workspace") or info.get("workspace")
        if workspace:
            return self.score_workspace(workspace, seed=seed)
        return self.score_completion(state.get("completion"), seed=seed)

    # verifiers 0.1.x ---------------------------------------------------------

    async def commons_reward(self, state: dict[str, Any], **kwargs: Any) -> float:
        """Reward function for `verifiers.Rubric`. Records `state["commons_outcome"]`.

        `Rubric` logs an exception and scores it 0. When the grader itself fails, the
        outcome starts with `grader_error`, so that 0 can be told apart from a wrong answer.
        """
        del kwargs
        try:
            outcome, reward = await asyncio.to_thread(self.score_state, state)
        except Exception as exc:
            state["commons_outcome"] = f"grader_error: {exc}"
            raise
        state["commons_outcome"] = outcome
        return reward

    async def score_rollout(self, state: dict[str, Any], score_sem: Any = None) -> None:
        """Set `reward` and `metrics` on a state. Raises if the grader itself fails."""
        if score_sem is None:
            reward = await self.commons_reward(state)
        else:
            async with score_sem:
                reward = await self.commons_reward(state)
        state["reward"] = reward
        state["metrics"] = {"commons_reward": reward}

    def to_rubric(self) -> Any:
        """Return a `verifiers.Rubric` (0.1.x) that uses this task's grader."""
        import verifiers  # type: ignore[import-not-found]

        rubric = getattr(verifiers, "Rubric", None)
        if rubric is None:
            raise GateError(
                "This verifiers release has no Rubric class. Use to_v1_task(), or install "
                "verifiers 0.1.x."
            )
        return rubric(funcs=[self.commons_reward], weights=[1.0])

    # verifiers 0.5.x ---------------------------------------------------------

    def to_v1_task(self) -> Any:
        """Return a `verifiers.v1.Task` that grades a trace.

        It reads `trace.info` the way `score_state` reads `state["info"]`: a `workspace`
        folder is graded if there is one, and the final reply otherwise.
        """
        import verifiers.v1 as vf  # type: ignore[import-not-found]

        scorer = self

        class CommonsTask(vf.Task[vf.TaskData, vf.State, vf.TaskConfig]):
            @vf.reward
            async def commons_reward(self, trace: Any) -> float:
                state = {"info": trace.info, "completion": trace.last_reply}
                try:
                    outcome, reward = await asyncio.to_thread(scorer.score_state, state)
                except Exception as exc:
                    trace.info["commons_outcome"] = f"grader_error: {exc}"
                    raise
                trace.info["commons_outcome"] = outcome
                return reward

        return CommonsTask(
            vf.TaskData(name=self.task_dir.name, prompt=self.instruction)
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="commons_harbor.py",
        description="Audit Harbor tasks, and export Commons tasks to the Harbor layout.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    audit = commands.add_parser(
        "audit", allow_abbrev=False, help="Audit every Harbor task under the paths."
    )
    audit.add_argument("paths", nargs="+", type=Path)
    audit.add_argument(
        "--backend",
        choices=("docker", "local"),
        default="docker",
        help="'local' runs the task's scripts on this machine without isolation.",
    )
    audit.add_argument("--jobs", type=int, default=4, help="Containers at a time.")
    audit.add_argument("--json-out", type=Path)
    export = commands.add_parser(
        "export", allow_abbrev=False, help="Write a Commons task as a Harbor task."
    )
    export.add_argument("task_dir", type=Path)
    export.add_argument("out_dir", type=Path)
    export.add_argument("--seed", type=int)
    export.add_argument(
        "--no-app",
        action="store_true",
        help="Do not install the desktop app in the image. Builds faster, for grader tests.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "export":
        try:
            done = export_harbor_task(
                args.task_dir, args.out_dir, seed=args.seed, install_app=not args.no_app
            )
        except Exception as exc:
            print(f"FAIL {args.task_dir}: {exc}", file=sys.stderr)
            return 1
        print(f"Exported {done['task_id']} to {done['out']}")
        for note in done["notes"]:
            print(f"NOTE: {note}")
        return 0

    results: list[dict[str, Any]] = []
    for root in args.paths:
        tasks = discover_harbor_tasks(root)
        if not tasks:
            results.append(
                {
                    "submission": str(root),
                    "passed": False,
                    "error": "no Harbor task found (looked for task.toml)",
                }
            )
        for task_dir in tasks:
            try:
                results.append(
                    audit_harbor_task(task_dir, backend=args.backend, jobs=args.jobs)
                )
            except Exception as exc:
                results.append(
                    {"submission": str(task_dir), "passed": False, "error": str(exc)}
                )
    for res in results:
        for state in res.get("states", []):
            print(f"  {state['reward']!s:>5}  {state['state']}")
        if res["passed"]:
            print(
                f"PASS {res['submission']} ({res['wrong_states_checked']} wrong states)"
            )
        else:
            print(f"FAIL {res['submission']}: {res['error']}", file=sys.stderr)
        for warning in res.get("warnings", []):
            print(f"  WARNING: {warning}")
    failed = sum(not res["passed"] for res in results)
    if args.json_out:
        report = {
            "passed": failed == 0,
            "checked": len(results),
            "failed": failed,
            "results": results,
        }
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
