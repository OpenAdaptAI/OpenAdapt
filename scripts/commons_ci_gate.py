#!/usr/bin/env python3
"""Automated CI gate for OpenAdapt Commons submissions (Track 1A and Track 1B).

Runs offline with zero telemetry:
- Track 1A (open-source app `cu.env/1.0` fixture):
  * Rejects symlinks and proprietary binaries.
  * Verifies any optional `bundle/` (`cu/1.0` canonical manifest, SHA-256 inventory,
    and Ed25519 signature).
  * Executes 10 consecutive clean resets with deterministic baseline policy checks.
  * Verifies `verify.py` rejects 1 planted wrong state (and unmodified `s_0`).
- Track 1B (Bring-Your-Own-License synthetic task kit):
  * Rejects symlinks and proprietary binaries.
  * Checks scrubbed Layer T recording (`cu.layer_t/1.0` JSON or signed `cu/1.0`
    bundle) and raw PII guards.
  * Executes 10 consecutive clean resets of synthetic `s_0` + output verification.
  * Verifies `verify.py` rejects 1 planted wrong output (and unmodified `s_0`).

Usage:
    python3 scripts/commons_ci_gate.py --submission commons/fixtures/track1a_sample_calc_budget
    python3 scripts/commons_ci_gate.py --all commons/fixtures --all commons/starters
    python3 scripts/commons_ci_gate.py --changed-from HEAD^1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol
from uuid import uuid4

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

REPO_ROOT = Path(__file__).resolve().parents[1]

CU_MANIFEST_TAG = b"CU/1.0\n"
CU_CORE_TABLES = ("episodes", "events", "frames", "geometry", "steps")
CU_ALLOWED_TABLES = frozenset(
    {"episodes", "events", "frames", "geometry", "masks", "rollouts", "speech", "steps", "trees"}
)
CU_HUB_FILES = frozenset({".gitattributes", ".gitignore", "README.md"})
CU_HUB_METADATA_RE = re.compile(
    r"\.huggingface/(?:\.gitignore|config\.yaml|config\.json|metadata\.json|"
    r"(?:download/)?(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_.-]+\.(?:metadata|lock))"
)
SAFE_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX128_RE = re.compile(r"^[0-9a-f]{128}$")

# Proprietary binaries and compiled installers are forbidden in all tracks.
FORBIDDEN_BINARY_EXTENSIONS = frozenset(
    {
        ".exe",
        ".msi",
        ".dmg",
        ".pkg",
        ".app",
        ".dll",
        ".so",
        ".dylib",
        ".deb",
        ".rpm",
        ".appimage",
        ".com",
        ".bat",
        ".scr",
    }
)

# Conservative raw PII patterns blocked in Track 1B scrubbed Layer T recordings.
PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("credit_card", re.compile(r"\b(?:\d[ -]*?){13,16}\b")),
    (
        "non_synthetic_email",
        re.compile(
            r"\b[A-Za-z0-9._%+-]+@(?!example\.(?:com|org|net)\b|synthetic\.invalid\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
        ),
    ),
)

SUBMISSION_MARKERS = ("env.yaml", "byol_task.yaml")


class GateError(ValueError):
    """Raised when a Commons submission fails a CI gate check."""


class Target(Protocol):
    def reset(self, seed: int) -> tuple[Any, dict]: ...
    def act(self, action: Any) -> tuple[Any, bool, dict]: ...
    def read(self) -> Any | None: ...
    def close(self) -> None: ...


Verifier = Callable[[Any, Any, Any], tuple[str, float | None]]
Policy = Callable[[Any, dict], Any]


def canonical_json(obj: Any) -> bytes:
    """Serialize JSON canonically with sorted keys and compact separators."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def check_directory_hygiene(root: Path) -> None:
    """Reject symlinks and forbidden proprietary binary files."""
    if not root.is_dir() or root.is_symlink():
        raise GateError(f"Submission path must be a real directory: {root}")
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for d in dirs:
            p = Path(base) / d
            if p.is_symlink():
                raise GateError(f"Symlink directory forbidden: {p}")
            if p.suffix.lower() in FORBIDDEN_BINARY_EXTENSIONS:
                raise GateError(f"Proprietary bundle directory forbidden: {p.name}")
        for name in sorted(files):
            p = Path(base) / name
            if p.is_symlink():
                raise GateError(f"Symlink file forbidden: {p}")
            if not p.is_file():
                raise GateError(f"Irregular file forbidden: {p}")
            if p.suffix.lower() in FORBIDDEN_BINARY_EXTENSIONS:
                raise GateError(
                    f"Proprietary binary file forbidden ({p.suffix}): {p.relative_to(root)}"
                )


def _load_python_module(path: Path) -> ModuleType:
    """Load a local Python file without creating cached bytecode."""
    if not path.is_file():
        raise GateError(f"Missing required Python file: {path}")
    mod_name = f"_oa_commons_gate_{uuid4().hex}"

    class _NoBytecodeLoader(SourceFileLoader):
        def get_code(self, fullname: str):  # type: ignore[override]
            return self.source_to_code(self.get_data(self.path), self.path)

    loader = _NoBytecodeLoader(mod_name, str(path))
    spec = spec_from_file_location(mod_name, path, loader=loader)
    if spec is None:
        raise GateError(f"Unable to load module spec from {path}")
    module = module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        loader.exec_module(module)
        return module
    finally:
        sys.modules.pop(mod_name, None)


def _load_task_modules(root: Path) -> tuple[ModuleType, ModuleType]:
    """Load fixture.py and verify.py under a private package without writing .pyc files."""
    pkg_name = f"_oa_commons_task_{uuid4().hex}"
    package = ModuleType(pkg_name)
    package.__path__ = [str(root)]
    sys.modules[pkg_name] = package

    class _NoBytecodeLoader(SourceFileLoader):
        def get_code(self, fullname: str):  # type: ignore[override]
            return self.source_to_code(self.get_data(self.path), self.path)

    def _load(stem: str) -> ModuleType:
        path = root / f"{stem}.py"
        if not path.is_file():
            raise GateError(f"Missing required Python file: {path}")
        loader = _NoBytecodeLoader(f"{pkg_name}.{stem}", str(path))
        spec = spec_from_file_location(loader.name, path, loader=loader)
        if spec is None:
            raise GateError(f"Unable to load module spec from {path}")
        module = module_from_spec(spec)
        sys.modules[spec.name] = module
        setattr(package, stem, module)
        loader.exec_module(module)
        return module

    try:
        verify_mod = _load("verify")
        fixture_mod = _load("fixture")
        return fixture_mod, verify_mod
    finally:
        for key in tuple(sys.modules):
            if key == pkg_name or key.startswith(pkg_name + "."):
                sys.modules.pop(key, None)


def _check_bundle_path(name: Any) -> None:
    if not isinstance(name, str) or not all(
        SAFE_SEGMENT_RE.fullmatch(part) for part in name.split("/")
    ):
        raise GateError(f"Unsafe bundle path: {name!r}")


def validate_cu_bundle(bundle_dir: Path) -> tuple[str, set[str]]:
    """Verify a signed cu/1.0 bundle directory (canonical manifest, inventory, Ed25519)."""
    if not bundle_dir.is_dir() or bundle_dir.is_symlink():
        raise GateError(f"Bundle path must be a real directory: {bundle_dir}")
    manifest_path = bundle_dir / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise GateError(f"Missing manifest.json in bundle: {bundle_dir}")

    raw = manifest_path.read_bytes()
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError(f"Invalid JSON in bundle manifest.json: {exc}") from exc

    if not isinstance(body, dict) or canonical_json(body) != raw or body.get("format") != "cu/1.0":
        raise GateError("Bundle manifest.json must be canonical JSON with format 'cu/1.0'")

    sig_hex = body.get("signature")
    pubkey_hex = body.get("public_key")
    if (
        not isinstance(sig_hex, str)
        or not isinstance(pubkey_hex, str)
        or not HEX128_RE.fullmatch(sig_hex)
        or not HEX64_RE.fullmatch(pubkey_hex)
    ):
        raise GateError("Bundle manifest.json has non-canonical public_key or signature")

    unsigned_body = {k: v for k, v in body.items() if k != "signature"}
    if set(unsigned_body) != {"format", "public_key", "license", "policy", "files"}:
        raise GateError("Bundle manifest.json has unexpected fields")
    if not all(
        isinstance(unsigned_body[k], str) and unsigned_body[k] for k in ("license", "policy")
    ):
        raise GateError("Bundle manifest.json requires non-empty license and policy")

    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex)).verify(
            bytes.fromhex(sig_hex), CU_MANIFEST_TAG + canonical_json(unsigned_body)
        )
    except InvalidSignature as exc:
        raise GateError("Invalid Ed25519 signature in bundle manifest.json") from exc

    declared_files = unsigned_body["files"]
    if not isinstance(declared_files, list):
        raise GateError("Bundle manifest.json files must be a list")
    declared_names: set[str] = set()
    for entry in declared_files:
        name = entry.get("path") if isinstance(entry, dict) else None
        _check_bundle_path(name)
        assert isinstance(name, str)
        declared_names.add(name)

    actual_files: dict[str, dict[str, Any]] = {}
    seen_lower: dict[str, Path] = {}
    for base, dirs, files in os.walk(bundle_dir):
        dirs.sort()
        for d in dirs:
            dp = Path(base) / d
            if dp.is_symlink():
                raise GateError(f"Symlink directory forbidden in bundle: {dp}")
        for fname in sorted(files):
            fp = Path(base) / fname
            if fp.is_symlink() or not fp.is_file():
                raise GateError(f"Irregular file forbidden in bundle: {fp}")
            rel = fp.relative_to(bundle_dir).as_posix()
            for parent in [*Path(rel).parents, Path(rel)]:
                low = parent.as_posix().lower()
                if seen_lower.setdefault(low, parent) != parent:
                    raise GateError(f"Case collision in bundle: {rel!r}")
            if rel not in declared_names and (
                rel in CU_HUB_FILES or CU_HUB_METADATA_RE.fullmatch(rel)
            ):
                continue
            _check_bundle_path(rel)
            if rel == "manifest.json":
                continue
            if rel.endswith(".parquet"):
                stem = rel[: -len(".parquet")]
                if stem not in CU_ALLOWED_TABLES:
                    raise GateError(f"Unknown parquet table in bundle: {rel!r}")
            actual_files[rel] = {
                "path": rel,
                "bytes": fp.stat().st_size,
                "sha256": sha256_file(fp),
            }

    for core in CU_CORE_TABLES:
        if f"{core}.parquet" not in actual_files:
            raise GateError(f"Bundle missing core table: {core}.parquet")

    actual_inventory = [actual_files[k] for k in sorted(actual_files)]
    if canonical_json(declared_files) != canonical_json(actual_inventory):
        raise GateError("Bundle file inventory does not match manifest.json")

    return hashlib.sha256(raw).hexdigest(), set(actual_files)


class Track1AEnvironment:
    """Apply step budget and score independent target reads for a cu.env/1.0 task."""

    def __init__(
        self, spec: dict[str, Any], target: Target, verifier: Verifier, policy: Policy | None
    ) -> None:
        self.id = spec["id"]
        self.instruction = spec["instruction"]
        self.seeds = tuple(spec["seeds"])
        self.max_steps = spec["max_steps"]
        self._goal = spec["goal"]
        self._target = target
        self._verify = verifier
        self._policy = policy
        self._remaining = 0
        self._before: Any = None

    def __enter__(self) -> Track1AEnvironment:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        self._remaining = 0
        self._target.close()

    def reset(self, seed: int | None = None) -> tuple[Any, dict[str, Any]]:
        self.close()
        seed = self.seeds[0] if seed is None else seed
        if type(seed) is not int or seed not in self.seeds:
            raise GateError(f"Unsupported seed {seed}, choose from {self.seeds}")
        try:
            observation, info = self._target.reset(seed=seed)
            self._before = self._target.read()
            if self._before is None:
                raise GateError("target.read() returned None on reset")
            self._remaining = self.max_steps
            return observation, info
        finally:
            if not self._remaining:
                self.close()

    def step(self, action: Any) -> tuple[Any, float | None, bool, bool, dict[str, Any]]:
        if not self._remaining:
            raise GateError("Call reset before stepping")
        left, self._remaining = self._remaining - 1, 0
        try:
            observation, complete, info = self._target.act(action)
            if complete:
                after = self._target.read()
                if after is None:
                    outcome, reward = "reconciliation_required", None
                else:
                    outcome, reward = self._verify(self._before, after, self._goal)
                if reward is not None:
                    reward = float(reward)
                    if not math.isfinite(reward):
                        raise GateError("Verifier returned non-finite reward")
                info = dict(info, outcome=outcome)
            elif left:
                self._remaining = left
                reward = 0.0
            else:
                info = dict(info, outcome="limit")
                reward = None
            return (
                observation,
                reward,
                complete and reward is not None,
                reward is None,
                info,
            )
        finally:
            if not self._remaining:
                self.close()


def load_track_1a_env(task_dir: Path) -> tuple[Track1AEnvironment, ModuleType, dict[str, Any]]:
    """Load a local cu.env/1.0 fixture without external package dependencies."""
    env_yaml = task_dir / "env.yaml"
    if not env_yaml.is_file():
        raise GateError("Track 1A requires env.yaml")
    spec = yaml.safe_load(env_yaml.read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or spec.get("format") != "cu.env/1.0":
        raise GateError("env.yaml must declare format: cu.env/1.0")
    for key in ("id", "instruction", "target", "verifier"):
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise GateError(f"env.yaml missing required string field: {key}")
    seeds = spec.get("seeds")
    if not isinstance(seeds, list) or not seeds or any(type(s) is not int for s in seeds):
        raise GateError("env.yaml seeds must be a non-empty list of integers")
    if type(spec.get("max_steps")) is not int or spec["max_steps"] < 1:
        raise GateError("env.yaml max_steps must be a positive integer")
    if "goal" not in spec:
        raise GateError("env.yaml missing goal")

    fixture_mod, verify_mod = _load_task_modules(task_dir)
    targets = getattr(fixture_mod, "TARGETS", None)
    verifiers = getattr(verify_mod, "VERIFIERS", None)
    if not isinstance(targets, dict) or spec["target"] not in targets:
        raise GateError(f"fixture.py must register TARGETS[{spec['target']!r}]")
    if not isinstance(verifiers, dict) or spec["verifier"] not in verifiers:
        raise GateError(f"verify.py must register VERIFIERS[{spec['verifier']!r}]")

    factory = targets[spec["target"]]
    verifier = verifiers[spec["verifier"]]
    policy = getattr(fixture_mod, "policy", None)
    if not callable(factory) or not callable(verifier) or (policy is not None and not callable(policy)):
        raise GateError("Invalid task entry point in fixture.py or verify.py")
    return Track1AEnvironment(spec, factory(), verifier, policy), fixture_mod, spec


def detect_track(submission_dir: Path) -> str:
    """Detect track ('1a' or '1b') from canonical marker files."""
    if (submission_dir / "env.yaml").is_file():
        return "1a"
    if (submission_dir / "byol_task.yaml").is_file():
        return "1b"
    raise GateError(
        f"Could not detect track in {submission_dir}; expected one of {SUBMISSION_MARKERS}"
    )


# ---------------------------------------------------------------------------
# Track 1A: Open-source app cu.env/1.0 fixture + verify.py
# ---------------------------------------------------------------------------


def validate_track_1a(submission_dir: Path, *, resets: int = 10) -> dict[str, Any]:
    """Validate a Track 1A cu.env/1.0 fixture."""
    check_directory_hygiene(submission_dir)
    if resets < 1:
        raise GateError("resets must be >= 1")

    bundle_digest: str | None = None
    bundle_dir = submission_dir / "bundle"
    if bundle_dir.is_dir():
        bundle_digest, _ = validate_cu_bundle(bundle_dir)

    env, fixture_mod, spec = load_track_1a_env(submission_dir)

    # 1. Run `resets` consecutive clean resets and verify baseline pass + determinism.
    seed_baseline_before: dict[int, Any] = {}
    with env:
        seeds = env.seeds
        for idx in range(resets):
            seed = seeds[idx % len(seeds)]
            obs, info = env.reset(seed=seed)
            before = env._before
            if before is None:
                raise GateError(f"Reset {idx + 1}: target.read() returned None")
            if before == env._goal:
                raise GateError(f"Reset {idx + 1}: initial state already equals goal")
            if seed in seed_baseline_before:
                if before != seed_baseline_before[seed]:
                    raise GateError(
                        f"Reset {idx + 1} (seed={seed}): non-deterministic state leak across resets"
                    )
            else:
                seed_baseline_before[seed] = before

            # Ensure unmodified initial state is rejected by verify.py.
            unmod_outcome, unmod_reward = env._verify(before, before, env._goal)
            if unmod_outcome == "verified" or (
                unmod_reward is not None and unmod_reward > 0.0
            ):
                raise GateError(
                    f"Reset {idx + 1}: verify.py accepted unmodified initial state"
                )

            if env._policy is None:
                raise GateError(
                    "Track 1A fixture.py must expose baseline policy(obs, info) for reset verification"
                )
            while True:
                action = env._policy(obs, info)
                obs, reward, terminated, truncated, info = env.step(action)
                if terminated or truncated:
                    break
            if not terminated or truncated or reward != 1.0 or info.get("outcome") != "verified":
                raise GateError(
                    f"Reset {idx + 1} (seed={seed}) failed baseline evaluation: "
                    f"reward={reward}, terminated={terminated}, truncated={truncated}, info={info}"
                )

        # 2. Plant 1 wrong state and assert verify.py rejects it.
        seed0 = seeds[0]
        env.reset(seed=seed0)
        before_wrong = env._before
        wrong_outcome: str
        wrong_reward: float | None

        if hasattr(fixture_mod, "WRONG_ACTION"):
            _, wrong_reward, _, _, wrong_info = env.step(fixture_mod.WRONG_ACTION)
            wrong_outcome = str(wrong_info.get("outcome", ""))
        elif callable(getattr(fixture_mod, "plant_wrong_state", None)):
            fixture_mod.plant_wrong_state(env._target)
            mutated_after = env._target.read()
            if mutated_after == before_wrong:
                raise GateError(
                    "plant_wrong_state() did not change target state from initial state"
                )
            if mutated_after == env._goal:
                raise GateError("plant_wrong_state() accidentally produced the goal state")
            wrong_outcome, wrong_reward = env._verify(
                before_wrong, mutated_after, env._goal
            )
        else:
            raise GateError(
                "Track 1A fixture.py must define WRONG_ACTION or plant_wrong_state(target) "
                "for planted wrong-state verification"
            )

        if wrong_outcome == "verified" or (
            wrong_reward is not None and wrong_reward > 0.0
        ):
            raise GateError(
                f"verify.py accepted planted wrong state: outcome={wrong_outcome!r}, reward={wrong_reward!r}"
            )

    return {
        "submission": str(submission_dir),
        "track": "1a",
        "task_id": spec["id"],
        "passed": True,
        "resets_passed": resets,
        "wrong_state_rejected": True,
        "wrong_state_outcome": wrong_outcome,
        "bundle_manifest_sha256": bundle_digest,
    }


# ---------------------------------------------------------------------------
# Track 1B: Bring-Your-Own-License (BYOL) synthetic task kit
# ---------------------------------------------------------------------------


def _scan_text_for_pii(text: str, source_label: str) -> None:
    for kind, pattern in PII_PATTERNS:
        if pattern.search(text):
            raise GateError(
                f"Potential unscrubbed PII ({kind}) detected in {source_label}"
            )


def validate_track_1b(submission_dir: Path, *, resets: int = 10) -> dict[str, Any]:
    """Validate a Track 1B BYOL synthetic task kit."""
    check_directory_hygiene(submission_dir)
    if resets < 1:
        raise GateError("resets must be >= 1")

    spec_path = submission_dir / "byol_task.yaml"
    if not spec_path.is_file():
        raise GateError("Track 1B requires byol_task.yaml")
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or spec.get("format") != "cu.byol/1.0":
        raise GateError("byol_task.yaml must declare format: cu.byol/1.0")
    if spec.get("license_model") != "byol":
        raise GateError("byol_task.yaml must set license_model: byol")
    if spec.get("synthetic_only") is not True:
        raise GateError("byol_task.yaml must set synthetic_only: true")

    for req_key in (
        "id",
        "app",
        "instruction",
        "starting_file",
        "expected_output_file",
        "wrong_output_file",
        "layer_t_recording",
        "verifier",
    ):
        if not isinstance(spec.get(req_key), str) or not spec[req_key].strip():
            raise GateError(f"byol_task.yaml missing required string field: {req_key}")

    s0_path = (submission_dir / spec["starting_file"]).resolve()
    expected_path = (submission_dir / spec["expected_output_file"]).resolve()
    wrong_path = (submission_dir / spec["wrong_output_file"]).resolve()
    rec_path = (submission_dir / spec["layer_t_recording"]).resolve()
    root_resolved = submission_dir.resolve()

    for label, p in (
        ("starting_file", s0_path),
        ("expected_output_file", expected_path),
        ("wrong_output_file", wrong_path),
        ("layer_t_recording", rec_path),
    ):
        try:
            p.relative_to(root_resolved)
        except ValueError as exc:
            raise GateError(f"{label} escapes submission directory: {p}") from exc
        if not p.exists():
            raise GateError(f"Missing {label}: {p}")

    # Validate scrubbed Layer T recording (either a signed cu/1.0 bundle or JSON).
    bundle_digest: str | None = None
    if rec_path.is_dir():
        bundle_digest, _ = validate_cu_bundle(rec_path)
    else:
        raw_rec = rec_path.read_text(encoding="utf-8")
        _scan_text_for_pii(raw_rec, spec["layer_t_recording"])
        rec = json.loads(raw_rec)
        if not isinstance(rec, dict) or rec.get("format") != "cu.layer_t/1.0":
            raise GateError("Layer T recording JSON must declare format: cu.layer_t/1.0")
        if rec.get("scrubbed") is not True or rec.get("synthetic_only") is not True:
            raise GateError(
                "Layer T recording must declare scrubbed: true and synthetic_only: true"
            )
        if not isinstance(rec.get("events"), list) or not rec["events"]:
            raise GateError("Layer T recording must include at least one scrubbed event")

    verify_mod = _load_python_module(submission_dir / "verify.py")
    verifiers = getattr(verify_mod, "VERIFIERS", None)
    if not isinstance(verifiers, dict) or spec["verifier"] not in verifiers:
        raise GateError(f"verify.py must register VERIFIERS[{spec['verifier']!r}]")
    verifier = verifiers[spec["verifier"]]
    goal = spec.get("goal", {})

    # 1. Run `resets` consecutive clean sandbox resets of s_0 -> expected output.
    s0_digest = sha256_file(s0_path)
    for idx in range(resets):
        with tempfile.TemporaryDirectory(prefix="oa_byol_reset_") as tmp:
            work_s0 = Path(tmp) / s0_path.name
            work_out = Path(tmp) / f"out_{expected_path.name}"
            shutil.copy2(s0_path, work_s0)
            if sha256_file(work_s0) != s0_digest:
                raise GateError(f"Reset {idx + 1}: s_0 digest mismatch")
            # Unmodified s_0 must not pass verification.
            u_outcome, u_reward = verifier(work_s0, work_s0, goal)
            if u_outcome == "verified" or (u_reward is not None and u_reward > 0.0):
                raise GateError(
                    f"Reset {idx + 1}: verify.py accepted unmodified starting file s_0"
                )
            shutil.copy2(expected_path, work_out)
            outcome, reward = verifier(work_s0, work_out, goal)
            if outcome != "verified" or reward != 1.0:
                raise GateError(
                    f"Reset {idx + 1}: verify.py rejected expected output: "
                    f"outcome={outcome!r}, reward={reward!r}"
                )

    # 2. Verify planted wrong output is rejected.
    with tempfile.TemporaryDirectory(prefix="oa_byol_wrong_") as tmp:
        work_s0 = Path(tmp) / s0_path.name
        work_wrong = Path(tmp) / f"wrong_{wrong_path.name}"
        shutil.copy2(s0_path, work_s0)
        shutil.copy2(wrong_path, work_wrong)
        wrong_outcome, wrong_reward = verifier(work_s0, work_wrong, goal)
        if wrong_outcome == "verified" or (
            wrong_reward is not None and wrong_reward > 0.0
        ):
            raise GateError(
                f"verify.py accepted planted wrong output: "
                f"outcome={wrong_outcome!r}, reward={wrong_reward!r}"
            )

    return {
        "submission": str(submission_dir),
        "track": "1b",
        "task_id": spec["id"],
        "app": spec["app"],
        "passed": True,
        "resets_passed": resets,
        "s0_sha256": s0_digest,
        "wrong_state_rejected": True,
        "wrong_state_outcome": wrong_outcome,
        "bundle_manifest_sha256": bundle_digest,
    }


# ---------------------------------------------------------------------------
# Discovery and CLI
# ---------------------------------------------------------------------------


def validate_submission(
    submission_dir: Path,
    *,
    track: str | None = None,
    resets: int = 10,
) -> dict[str, Any]:
    resolved_track = (track or detect_track(submission_dir)).lower()
    if resolved_track == "1a":
        return validate_track_1a(submission_dir, resets=resets)
    if resolved_track == "1b":
        return validate_track_1b(submission_dir, resets=resets)
    raise GateError(f"Unsupported track: {resolved_track!r}")


def discover_submissions(root: Path) -> list[Path]:
    """Find all direct or nested submission directories under root."""
    found: list[Path] = []
    if not root.is_dir():
        return found
    for marker in SUBMISSION_MARKERS:
        if (root / marker).is_file():
            return [root]
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        if any((child / marker).is_file() for marker in SUBMISSION_MARKERS):
            found.append(child)
    return found


def discover_changed_submissions(base_ref: str, repo_root: Path = REPO_ROOT) -> list[Path]:
    """Find submission directories touched relative to base_ref under commons/."""
    proc = subprocess.run(
        ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    candidates: set[Path] = set()
    for rel in proc.stdout.splitlines():
        rel_path = Path(rel.strip())
        parts = rel_path.parts
        if len(parts) >= 3 and parts[0] == "commons" and parts[1] in (
            "submissions",
            "fixtures",
            "starters",
        ):
            sub_dir = repo_root / parts[0] / parts[1] / parts[2]
            if sub_dir.is_dir() and any(
                (sub_dir / marker).is_file() for marker in SUBMISSION_MARKERS
            ):
                candidates.add(sub_dir)
    return sorted(candidates)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="commons_ci_gate.py",
        description="Automated offline CI gate for OpenAdapt Commons submissions (Track 1A and 1B).",
    )
    parser.add_argument(
        "--submission",
        action="append",
        type=Path,
        default=[],
        help="Path to a single Commons submission directory (repeatable).",
    )
    parser.add_argument(
        "--all",
        dest="all_roots",
        action="append",
        type=Path,
        default=[],
        help="Scan a directory for all submission subdirectories (repeatable).",
    )
    parser.add_argument(
        "--changed-from",
        metavar="GIT_REF",
        help="Discover changed submissions under commons/ relative to GIT_REF.",
    )
    parser.add_argument(
        "--track",
        choices=("1a", "1b"),
        help="Override automatic track detection for --submission.",
    )
    parser.add_argument(
        "--resets",
        type=int,
        default=10,
        help="Number of consecutive clean resets to run for Track 1A/1B (default: 10).",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        help="Write structured validation summary JSON to this path.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    targets: list[Path] = []
    seen: set[Path] = set()
    for p in args.submission:
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            targets.append(p)
    for root in args.all_roots:
        for sub in discover_submissions(root):
            rp = sub.resolve()
            if rp not in seen:
                seen.add(rp)
                targets.append(sub)
    if args.changed_from:
        for sub in discover_changed_submissions(args.changed_from):
            rp = sub.resolve()
            if rp not in seen:
                seen.add(rp)
                targets.append(sub)

    if not targets:
        summary = {"passed": True, "checked": 0, "failed": 0, "results": []}
        if args.json_out:
            args.json_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        print("OK: no Commons submissions selected to validate.")
        return 0

    results: list[dict[str, Any]] = []
    failures = 0
    for sub in targets:
        try:
            res = validate_submission(
                sub,
                track=args.track,
                resets=args.resets,
            )
            results.append(res)
            print(f"PASS [track {res['track']}] {sub} (task_id={res.get('task_id')})")
        except Exception as exc:
            failures += 1
            results.append(
                {
                    "submission": str(sub),
                    "passed": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            print(f"FAIL {sub}: {exc}", file=sys.stderr)

    summary = {
        "passed": failures == 0,
        "checked": len(results),
        "failed": failures,
        "results": results,
    }
    if args.json_out:
        args.json_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
