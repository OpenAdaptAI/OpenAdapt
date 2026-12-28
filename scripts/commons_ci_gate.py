#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyyaml>=6.0", "cryptography>=42.0"]
# ///
"""Automated CI gate for OpenAdapt Commons submissions (Track 1A, Track 1B, and Red-Team).

Runs offline with zero telemetry:
- Track 1A (open-source app `cu.env/1.0` fixture):
  * Rejects symlinks and proprietary binaries.
  * Rejects verifiers that use mocks or monkeypatching (also in Track 1B and Red-Team).
  * Checks task maturity tier (`Fixture tested`, `App tested`, `Independently reproduced`),
    flags trivial in-memory stubs in `Fixture tested`, and blocks them from `App tested`.
  * Verifies any optional `bundle/` (`cu/1.0` canonical manifest, SHA-256 inventory,
    Ed25519 signature, and `manifest.json` task ID match against `env.yaml`).
  * Runs repeated-seed reset-determinism checks (comparing starting state across two
    resets of the same seed after policy mutation) plus 10 consecutive clean resets.
  * Verifies `verify.py` rejects planted wrong states (and unmodified `s_0`).
- Track 1B (Bring-Your-Own-License synthetic task kit):
  * Rejects symlinks and proprietary binaries.
  * Checks scrubbed Layer T recording (`cu.layer_t/1.0` JSON or signed `cu/1.0`
    bundle) and raw PII guards.
  * Runs 10 consecutive clean sandbox resets of synthetic `s_0` + output verification.
  * Verifies `verify.py` rejects 1 planted wrong output (and unmodified `s_0`).
- Red-Team (`cu.redteam/1.0` verifier-break submission):
  * Verifies `attack.py` breaks the unhardened target verifier (`false_pass` or `false_fail`).
  * Verifies `hardened_verify.py` catches the attack while still passing 10 clean resets
    and rejecting unmodified `s_0` and existing wrong-state controls.
  * Executes `regression_test.py`.
- Signed public receipts (`--emit-receipt`, `--verify-receipts`):
  * Emits and cryptographically verifies Ed25519-signed Commons receipts against `KEYS.json`.

Usage:
    uv run scripts/commons_ci_gate.py --all commons/fixtures --all commons/starters
    uv run scripts/commons_ci_gate.py --submission commons/fixtures/track1a_calc_app_tested
    uv run scripts/commons_ci_gate.py --all tasks/ --fail-on-empty
    uv run scripts/commons_ci_gate.py --harbor-dir harbor-tasks/
    uv run scripts/commons_ci_gate.py --changed-from HEAD^1
    uv run scripts/commons_ci_gate.py --verify-receipts commons/receipts
"""

from __future__ import annotations

import argparse
import ast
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
from datetime import datetime, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol
from uuid import uuid4

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

REPO_ROOT = Path(__file__).resolve().parents[1]

CU_MANIFEST_TAG = b"CU/1.0\n"
COMMONS_RECEIPT_TAG = b"OPENADAPT-COMMONS-RECEIPT/0.2\n"
RECEIPT_SCHEMA_VERSION = "commons.receipt/0.2"

CU_CORE_TABLES = ("episodes", "events", "frames", "geometry", "steps")
CU_ALLOWED_TABLES = frozenset(
    {
        "episodes",
        "events",
        "frames",
        "geometry",
        "masks",
        "rollouts",
        "speech",
        "steps",
        "trees",
    }
)
CU_HUB_FILES = frozenset({".gitattributes", ".gitignore", "README.md"})
CU_HUB_METADATA_RE = re.compile(
    r"\.huggingface/(?:\.gitignore|config\.yaml|config\.json|metadata\.json|"
    r"(?:download/)?(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_.-]+\.(?:metadata|lock))"
)
SAFE_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX128_RE = re.compile(r"^[0-9a-f]{128}$")
ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
HANDLE_RE = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9._-]{0,38}[a-zA-Z0-9])?$")

MATURITY_MAP: dict[str, str] = {
    "fixture_tested": "Fixture tested",
    "fixture tested": "Fixture tested",
    "app_tested": "App tested",
    "app tested": "App tested",
    "independently_reproduced": "Independently reproduced",
    "independently reproduced": "Independently reproduced",
}
VALID_MATURITY_TIERS = ("Fixture tested", "App tested", "Independently reproduced")
VALID_RECEIPT_TRACKS = ("1A", "1B", "red-team")
VALID_OUTCOME_KINDS = ("pass", "wrong_state_rejected", "verifier_break_locked")
RECEIPT_REQUIRED_FIELDS = (
    "schema_version",
    "receipt_id",
    "handle",
    "track",
    "task_id",
    "app",
    "maturity_tier",
    "pass",
    "outcome_kind",
    "reset_count",
    "wrong_state_rejected",
    "baseline_fixture",
    "source_pr_url",
    "commit_sha",
    "timestamp_utc",
    "independent_reproductions",
    "stock_vlm_pass_rate",
    "frontier_gap",
    "public_key_hex",
    "signature_hex",
)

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

# Names that replace real saved state with canned answers when used in a verifier.
VERIFIER_MOCK_NAMES = frozenset(
    {"MagicMock", "AsyncMock", "MonkeyPatch", "monkeypatch"}
)
VERIFIER_MOCK_MODULES = ("unittest.mock", "mock", "pytest_mock")

SUBMISSION_MARKERS = ("env.yaml", "byol_task.yaml", "redteam.yaml")
HARBOR_MARKER = "task.toml"
UNVERIFIED_REPRODUCTION = "unverified_reproduction_claim"

# Handles that run the project's own CI. Their receipts never count as a reproduction.
MAINTAINER_HANDLES = frozenset({"openadapt-baseline", "openadapt-commons-ci"})

# What a fixture's own `info["backend"]` label means. Other labels are reported unchanged.
BACKEND_LIBREOFFICE = "libreoffice"
BACKEND_XML_FALLBACK = "python-xml-fallback"
BACKEND_NOT_REPORTED = "not-reported"
BACKEND_ALIASES = {
    "libreoffice": BACKEND_LIBREOFFICE,
    "soffice-headless": BACKEND_LIBREOFFICE,
    "ods-subprocess": BACKEND_XML_FALLBACK,
    "odt-only": BACKEND_XML_FALLBACK,
}

# AST tokens indicating real file or app/process interaction rather than an in-memory stub.
FILE_IO_MODULES = frozenset(
    {
        "csv",
        "json",
        "os",
        "pathlib",
        "shutil",
        "sqlite3",
        "subprocess",
        "tempfile",
        "xml",
        "zipfile",
    }
)
FILE_IO_CALLS = frozenset(
    {
        "open",
        "Path",
        "TemporaryDirectory",
        "mkdtemp",
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "ZipFile",
        "run",
        "Popen",
        "check_output",
    }
)
APP_EXEC_MODULES = frozenset({"subprocess", "zipfile", "xml", "sqlite3"})
APP_EXEC_TOKENS = frozenset(
    {
        "soffice",
        "libreoffice",
        "docker",
        "subprocess",
        "ZipFile",
        ".ods",
        ".xlsx",
        ".docx",
        "reopen",
    }
)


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


def state_fingerprint(state: Any) -> str:
    """Compute a deterministic SHA-256 fingerprint of a target state object."""
    try:
        payload = canonical_json(state)
    except (TypeError, ValueError):
        payload = repr(state).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def normalize_maturity_tier(raw: Any, *, default: str = "Fixture tested") -> str:
    """Normalize a spec maturity field into one of the three canonical tier labels."""
    if raw is None:
        return default
    if not isinstance(raw, str) or not raw.strip():
        raise GateError(f"Invalid maturity value: {raw!r}")
    key = raw.strip().lower()
    if key not in MATURITY_MAP:
        raise GateError(
            f"Unsupported maturity {raw!r}; expected one of: "
            "fixture_tested, app_tested, independently_reproduced"
        )
    return MATURITY_MAP[key]


def _is_mock_module(name: str) -> bool:
    return any(
        name == mod or name.startswith(mod + ".") for mod in VERIFIER_MOCK_MODULES
    )


def check_verifier_has_no_mocks(verifier_path: Path) -> None:
    """Reject a verifier that uses mocks or monkeypatching instead of real saved state.

    Parses the file without running it, so call this before importing the verifier.
    """
    if not verifier_path.is_file():
        raise GateError(f"Missing required Python file: {verifier_path}")
    try:
        tree = ast.parse(
            verifier_path.read_text(encoding="utf-8"), filename=str(verifier_path)
        )
    except SyntaxError as exc:
        raise GateError(f"Syntax error in {verifier_path.name}: {exc}") from exc

    for node in ast.walk(tree):
        found: str | None = None
        if isinstance(node, ast.Import):
            found = next((a.name for a in node.names if _is_mock_module(a.name)), None)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            imported = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
            found = next((name for name in imported if _is_mock_module(name)), None)
        elif isinstance(node, ast.Call):
            # importlib.import_module("unittest.mock") and __import__("unittest.mock")
            func = node.func
            func_name = (
                func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            )
            if func_name in ("import_module", "__import__"):
                found = next(
                    (
                        a.value
                        for a in node.args
                        if isinstance(a, ast.Constant)
                        and isinstance(a.value, str)
                        and _is_mock_module(a.value)
                    ),
                    None,
                )
        elif isinstance(node, ast.Name) and node.id in VERIFIER_MOCK_NAMES:
            found = node.id
        elif isinstance(node, ast.arg) and node.arg in VERIFIER_MOCK_NAMES:
            found = node.arg
        elif isinstance(node, ast.Attribute) and node.attr in VERIFIER_MOCK_NAMES:
            found = node.attr
        if found:
            line = getattr(node, "lineno", 0)
            raise GateError(
                f"Mock in verifier forbidden: {verifier_path.name}:{line} uses {found!r}. "
                "A verifier must check the state the task saved."
            )


def inspect_task_rigor(task_dir: Path, maturity_tier: str) -> list[str]:
    """Detect trivial in-memory stubs and enforce App tested execution requirements.

    Returns a list of non-fatal warning strings for Fixture tested submissions, and raises
    GateError when a trivial stub or offline-only fixture claims App tested maturity.
    """
    warnings_out: list[str] = []
    fixture_path = task_dir / "fixture.py"
    verify_path = task_dir / "verify.py"
    if not fixture_path.is_file() or not verify_path.is_file():
        return warnings_out

    fixture_src = fixture_path.read_text(encoding="utf-8")
    verify_src = verify_path.read_text(encoding="utf-8")
    try:
        fixture_tree = ast.parse(fixture_src, filename=str(fixture_path))
        verify_tree = ast.parse(verify_src, filename=str(verify_path))
    except SyntaxError as exc:
        raise GateError(f"Syntax error while inspecting task code: {exc}") from exc

    imported_roots: set[str] = set()
    called_names: set[str] = set()
    for node in ast.walk(fixture_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called_names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                called_names.add(node.func.attr)

    has_file_or_process_io = bool(
        (imported_roots & FILE_IO_MODULES) or (called_names & FILE_IO_CALLS)
    )
    has_app_execution = bool(
        (imported_roots & APP_EXEC_MODULES)
        or any(token in fixture_src for token in APP_EXEC_TOKENS)
    )

    verify_has_branch = any(
        isinstance(node, (ast.If, ast.IfExp, ast.Compare))
        for node in ast.walk(verify_tree)
    )

    is_trivial_stub = (not has_file_or_process_io) or (not verify_has_branch)

    if is_trivial_stub:
        msg = (
            "trivial_stub_detected: fixture.py appears to be a pure in-memory stub "
            "without real file or app verification"
        )
        if maturity_tier in ("App tested", "Independently reproduced"):
            raise GateError(
                f"Trivial stub blocked from {maturity_tier!r} maturity tier: {msg}"
            )
        warnings_out.append(msg)
    elif (
        maturity_tier in ("App tested", "Independently reproduced")
        and not has_app_execution
    ):
        raise GateError(
            f"Submission declares {maturity_tier!r} maturity without real app or "
            "second-process document execution/verification signals in fixture.py"
        )

    return warnings_out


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


def _extract_bundle_task_id(unsigned_body: dict[str, Any]) -> str | None:
    """Extract task_id from manifest.json top-level field or JSON-encoded policy."""
    top = unsigned_body.get("task_id")
    if isinstance(top, str) and top.strip():
        return top.strip()
    policy_raw = unsigned_body.get("policy")
    if isinstance(policy_raw, str) and policy_raw.strip().startswith("{"):
        try:
            policy_obj = json.loads(policy_raw)
        except json.JSONDecodeError:
            return None
        if isinstance(policy_obj, dict):
            direct = policy_obj.get("task_id")
            if isinstance(direct, str) and direct.strip():
                return direct.strip()
            prov = policy_obj.get("provenance")
            if isinstance(prov, dict):
                prov_id = prov.get("task_id")
                if isinstance(prov_id, str) and prov_id.strip():
                    return prov_id.strip()
    return None


def validate_cu_bundle(
    bundle_dir: Path,
    *,
    expected_task_ids: set[str] | None = None,
) -> tuple[str, set[str]]:
    """Verify a signed cu/1.0 bundle directory (canonical manifest, inventory, Ed25519, task_id)."""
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

    if (
        not isinstance(body, dict)
        or canonical_json(body) != raw
        or body.get("format") != "cu/1.0"
    ):
        raise GateError(
            "Bundle manifest.json must be canonical JSON with format 'cu/1.0'"
        )

    sig_hex = body.get("signature")
    pubkey_hex = body.get("public_key")
    if (
        not isinstance(sig_hex, str)
        or not isinstance(pubkey_hex, str)
        or not HEX128_RE.fullmatch(sig_hex)
        or not HEX64_RE.fullmatch(pubkey_hex)
    ):
        raise GateError(
            "Bundle manifest.json has non-canonical public_key or signature"
        )

    unsigned_body = {k: v for k, v in body.items() if k != "signature"}
    required_keys = {"format", "public_key", "license", "policy", "files"}
    optional_keys = {"task_id"}
    if not required_keys.issubset(unsigned_body) or not set(unsigned_body).issubset(
        required_keys | optional_keys
    ):
        raise GateError("Bundle manifest.json has unexpected fields")
    if not all(
        isinstance(unsigned_body[k], str) and unsigned_body[k]
        for k in ("license", "policy")
    ):
        raise GateError("Bundle manifest.json requires non-empty license and policy")

    if expected_task_ids is not None:
        bundle_task_id = _extract_bundle_task_id(unsigned_body)
        if not bundle_task_id:
            raise GateError(
                "Bundle manifest.json must declare task_id matching env.yaml task_id or folder slug"
            )
        if bundle_task_id not in expected_task_ids:
            raise GateError(
                f"Bundle manifest.json task_id {bundle_task_id!r} does not match submission "
                f"task ID or slug {sorted(expected_task_ids)}"
            )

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
        self,
        spec: dict[str, Any],
        target: Target,
        verifier: Verifier,
        policy: Policy | None,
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
        self.backends_seen: set[str] = set()
        self._after: Any = None

    def __enter__(self) -> Track1AEnvironment:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        self._remaining = 0
        self._target.close()

    def reset(self, seed: int | None = None) -> tuple[Any, dict[str, Any]]:
        self.close()
        self._after = None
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
            if isinstance(info, dict) and info.get("backend"):
                self.backends_seen.add(str(info["backend"]))
            if complete:
                after = self._after = self._target.read()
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


def load_track_1a_env(
    task_dir: Path,
) -> tuple[Track1AEnvironment, ModuleType, dict[str, Any]]:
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
    if (
        not isinstance(seeds, list)
        or not seeds
        or any(type(s) is not int for s in seeds)
    ):
        raise GateError("env.yaml seeds must be a non-empty list of integers")
    if type(spec.get("max_steps")) is not int or spec["max_steps"] < 1:
        raise GateError("env.yaml max_steps must be a positive integer")
    if "goal" not in spec:
        raise GateError("env.yaml missing goal")

    check_verifier_has_no_mocks(task_dir / "verify.py")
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
    if (
        not callable(factory)
        or not callable(verifier)
        or (policy is not None and not callable(policy))
    ):
        raise GateError("Invalid task entry point in fixture.py or verify.py")
    return Track1AEnvironment(spec, factory(), verifier, policy), fixture_mod, spec


def resolve_execution_backend(labels: set[str]) -> str:
    """Name the backend that ran the task, from what the fixture reported per action."""
    names = sorted({BACKEND_ALIASES.get(label, label) for label in labels})
    if not names:
        return BACKEND_NOT_REPORTED
    return names[0] if len(names) == 1 else "mixed:" + "+".join(names)


def find_reproducers(
    receipts_dir: Path, *, task_id: str, track: str
) -> tuple[str | None, list[str]]:
    """Return (author handle, other people with a passing signed receipt) for one task.

    The author is the handle on the earliest passing receipt. The project's own CI counts
    as the author only of its baseline fixtures, and never as a reproducer. Every receipt in the folder
    must verify against KEYS.json, so one tampered file voids all of them.
    """
    passing = sorted(
        (
            rec
            for rec in verify_receipts_dir(receipts_dir)
            if rec["task_id"] == task_id
            and rec["track"] == _normalize_receipt_track(track)
            and rec["pass"] is True
            and rec["wrong_state_rejected"] is True
            and (
                rec["baseline_fixture"]
                or rec["handle"].lower() not in MAINTAINER_HANDLES
            )
        ),
        key=lambda rec: rec["timestamp_utc"],
    )
    if not passing:
        return None, []
    author = passing[0]["handle"].lower()
    others = {rec["handle"].lower() for rec in passing}
    return author, sorted(others - {author} - MAINTAINER_HANDLES)


def resolve_maturity(
    spec: dict[str, Any], *, track: str, receipts_dir: Path | None = None
) -> tuple[str, int, list[str]]:
    """Return (tier, verified reproductions, warnings) for a task spec.

    `Independently reproduced` needs signed receipts from people other than the author.
    A number in the YAML file is only a claim. An unproven one drops to `App tested` on
    Track 1A, where the gate checks that tier, and to `Fixture tested` elsewhere.
    """
    tier = normalize_maturity_tier(spec.get("maturity"))
    if tier != "Independently reproduced":
        return tier, 0, []
    claimed = spec.get("independent_reproductions", 0)
    if type(claimed) is not int or claimed < 1:
        raise GateError(
            "maturity 'independently_reproduced' requires integer independent_reproductions >= 1"
        )
    receipts = receipts_dir or REPO_ROOT / "commons" / "receipts"
    try:
        author, reproducers = find_reproducers(
            receipts, task_id=str(spec.get("id")), track=track
        )
        found = f"author={author}, reproducers={reproducers}"
    except GateError as exc:
        reproducers, found = [], f"receipts not usable: {exc}"
    if len(reproducers) >= claimed:
        return tier, len(reproducers), []
    lowered = "App tested" if track == "1a" else "Fixture tested"
    return (
        lowered,
        0,
        [
            f"{UNVERIFIED_REPRODUCTION}: env claims {claimed} independent reproduction(s), "
            f"signed receipts prove {len(reproducers)} ({found}). Tier lowered to {lowered!r}."
        ],
    )


def detect_track(submission_dir: Path) -> str:
    """Detect track ('1a', '1b', 'red-team', or 'harbor') from canonical marker files."""
    if (submission_dir / "redteam.yaml").is_file():
        return "red-team"
    if (submission_dir / "env.yaml").is_file():
        return "1a"
    if (submission_dir / "byol_task.yaml").is_file():
        return "1b"
    if (submission_dir / HARBOR_MARKER).is_file():
        return "harbor"
    raise GateError(
        f"Could not detect track in {submission_dir}; expected one of "
        f"{(*SUBMISSION_MARKERS, HARBOR_MARKER)}"
    )


def _run_track1a_reset_and_determinism_suite(
    env: Track1AEnvironment,
    *,
    resets: int,
    verifier: Verifier | None = None,
) -> list[int]:
    """Verify repeated-seed determinism after mutation and run `resets` clean resets."""
    active_verify = verifier or env._verify
    orig_verify = env._verify
    env._verify = active_verify
    try:
        if env._policy is None:
            raise GateError(
                "Track 1A fixture.py must expose baseline policy(obs, info) for reset verification"
            )
        seeds = env.seeds
        determinism_seeds = list(dict.fromkeys(seeds[: min(len(seeds), 3)]))
        seed_baseline: dict[int, tuple[Any, str]] = {}

        # 1. Explicit repeated-seed determinism check: reset(s) -> mutate via policy -> reset(s).
        for seed in determinism_seeds:
            obs1, info1 = env.reset(seed=seed)
            before1 = env._before
            if before1 is None:
                raise GateError(
                    f"Determinism check (seed={seed}): target.read() returned None"
                )
            if before1 == env._goal:
                raise GateError(
                    f"Determinism check (seed={seed}): initial state already equals goal"
                )
            fp1 = state_fingerprint(before1)

            while True:
                action = env._policy(obs1, info1)
                obs1, reward, terminated, truncated, info1 = env.step(action)
                if terminated or truncated:
                    break
            if (
                not terminated
                or truncated
                or reward != 1.0
                or info1.get("outcome") != "verified"
            ):
                raise GateError(
                    f"Determinism check (seed={seed}) failed baseline evaluation: "
                    f"reward={reward}, terminated={terminated}, truncated={truncated}, info={info1}"
                )

            # Reset a second time for the SAME seed and require an identical starting state.
            env.reset(seed=seed)
            before2 = env._before
            fp2 = state_fingerprint(before2)
            if before2 != before1 or fp2 != fp1:
                raise GateError(
                    f"Non-deterministic reset for seed={seed}: repeated reset diverged "
                    f"after policy mutation ({fp1[:12]} != {fp2[:12]})"
                )
            seed_baseline[seed] = (before1, fp1)

        # 2. Run `resets` consecutive clean resets across seeds.
        for idx in range(resets):
            seed = seeds[idx % len(seeds)]
            obs, info = env.reset(seed=seed)
            before = env._before
            if before is None:
                raise GateError(f"Reset {idx + 1}: target.read() returned None")
            if before == env._goal:
                raise GateError(f"Reset {idx + 1}: initial state already equals goal")
            fp = state_fingerprint(before)
            if seed in seed_baseline:
                expected_before, expected_fp = seed_baseline[seed]
                if before != expected_before or fp != expected_fp:
                    raise GateError(
                        f"Reset {idx + 1} (seed={seed}): non-deterministic state leak across resets"
                    )
            else:
                seed_baseline[seed] = (before, fp)

            # Unmodified initial state must be rejected by verify.py.
            unmod_outcome, unmod_reward = active_verify(before, before, env._goal)
            if unmod_outcome == "verified" or (
                unmod_reward is not None and unmod_reward > 0.0
            ):
                raise GateError(
                    f"Reset {idx + 1}: verify.py accepted unmodified initial state"
                )

            while True:
                action = env._policy(obs, info)
                obs, reward, terminated, truncated, info = env.step(action)
                if terminated or truncated:
                    break
            if (
                not terminated
                or truncated
                or reward != 1.0
                or info.get("outcome") != "verified"
            ):
                raise GateError(
                    f"Reset {idx + 1} (seed={seed}) failed baseline evaluation: "
                    f"reward={reward}, terminated={terminated}, truncated={truncated}, info={info}"
                )

        return determinism_seeds
    finally:
        env._verify = orig_verify


def _check_track1a_wrong_states(
    env: Track1AEnvironment,
    fixture_mod: ModuleType,
    *,
    verifier: Verifier | None = None,
) -> tuple[str, int]:
    """Run planted wrong-state controls and confirm verify.py rejects every one."""
    active_verify = verifier or env._verify
    orig_verify = env._verify
    env._verify = active_verify
    try:
        seed0 = env.seeds[0]
        wrong_actions: list[Any] = []
        if hasattr(fixture_mod, "WRONG_ACTIONS"):
            raw_actions = fixture_mod.WRONG_ACTIONS
            if not isinstance(raw_actions, (list, tuple)) or not raw_actions:
                raise GateError("WRONG_ACTIONS must be a non-empty list or tuple")
            wrong_actions.extend(raw_actions)
        elif hasattr(fixture_mod, "WRONG_ACTION"):
            wrong_actions.append(fixture_mod.WRONG_ACTION)

        last_outcome = ""
        checked_count = 0
        planted_count = 0

        if wrong_actions:
            for idx, wrong_action in enumerate(wrong_actions, start=1):
                env.reset(seed=seed0)
                _, wrong_reward, _, _, wrong_info = env.step(wrong_action)
                wrong_outcome = str(wrong_info.get("outcome", ""))
                if wrong_outcome == "verified" or (
                    wrong_reward is not None and wrong_reward > 0.0
                ):
                    raise GateError(
                        f"verify.py accepted planted wrong state #{idx}: "
                        f"outcome={wrong_outcome!r}, reward={wrong_reward!r}"
                    )
                last_outcome = wrong_outcome
                checked_count += 1
                if env._after is not None and env._after != env._before:
                    planted_count += 1
            # Rejecting an unchanged, unfinished or unreadable state shows nothing
            # about verify.py, so at least one action must save a wrong state.
            if not planted_count:
                raise GateError(
                    "WRONG_ACTION planted no wrong state: the saved state was "
                    "unchanged or could not be read"
                )
        elif callable(getattr(fixture_mod, "plant_wrong_state", None)):
            env.reset(seed=seed0)
            before_wrong = env._before
            fixture_mod.plant_wrong_state(env._target)
            mutated_after = env._target.read()
            if mutated_after == before_wrong:
                raise GateError(
                    "plant_wrong_state() did not change target state from initial state"
                )
            if mutated_after == env._goal:
                raise GateError(
                    "plant_wrong_state() accidentally produced the goal state"
                )
            wrong_outcome, wrong_reward = active_verify(
                before_wrong, mutated_after, env._goal
            )
            if wrong_outcome == "verified" or (
                wrong_reward is not None and wrong_reward > 0.0
            ):
                raise GateError(
                    f"verify.py accepted planted wrong state: "
                    f"outcome={wrong_outcome!r}, reward={wrong_reward!r}"
                )
            last_outcome = wrong_outcome
            checked_count = 1
        else:
            raise GateError(
                "Track 1A fixture.py must define WRONG_ACTION, WRONG_ACTIONS, or "
                "plant_wrong_state(target) for planted wrong-state verification"
            )

        return last_outcome, checked_count
    finally:
        env._verify = orig_verify


# ---------------------------------------------------------------------------
# Track 1A: Open-source app cu.env/1.0 fixture + verify.py
# ---------------------------------------------------------------------------


def validate_track_1a(
    submission_dir: Path, *, resets: int = 10, receipts_dir: Path | None = None
) -> dict[str, Any]:
    """Validate a Track 1A cu.env/1.0 fixture."""
    check_directory_hygiene(submission_dir)
    if resets < 1:
        raise GateError("resets must be >= 1")

    env, fixture_mod, spec = load_track_1a_env(submission_dir)
    maturity_tier, repro_count, warnings_out = resolve_maturity(
        spec, track="1a", receipts_dir=receipts_dir
    )
    warnings_out += inspect_task_rigor(submission_dir, maturity_tier)

    bundle_digest: str | None = None
    bundle_dir = submission_dir / "bundle"
    if bundle_dir.is_dir():
        bundle_digest, _ = validate_cu_bundle(
            bundle_dir,
            expected_task_ids={spec["id"], submission_dir.name},
        )

    with env:
        determinism_seeds = _run_track1a_reset_and_determinism_suite(env, resets=resets)
        wrong_outcome, wrong_count = _check_track1a_wrong_states(env, fixture_mod)

    execution_backend = resolve_execution_backend(env.backends_seen)
    if execution_backend == BACKEND_NOT_REPORTED and maturity_tier != "Fixture tested":
        # Importing subprocess proves nothing, so the run itself has to name what it used.
        warnings_out.append(
            f"no_app_evidence: act() never reported info['backend'], so nothing shows that "
            f"an app or document file was used. Tier lowered from {maturity_tier!r} to "
            "'Fixture tested'."
        )
        maturity_tier, repro_count = "Fixture tested", 0
    elif (
        BACKEND_XML_FALLBACK in execution_backend and maturity_tier != "Fixture tested"
    ):
        warnings_out.append(
            f"app_not_launched: this run used {execution_backend}. The saved file was "
            "checked, but LibreOffice did not open it."
        )

    return {
        "submission": str(submission_dir),
        "track": "1a",
        "task_id": spec["id"],
        "app": str(spec.get("app", "unknown")),
        "maturity_tier": maturity_tier,
        "passed": True,
        "outcome_kind": "pass",
        "execution_backend": execution_backend,
        "resets_passed": resets,
        "independent_reproductions": repro_count,
        "determinism_checked_seeds": determinism_seeds,
        "wrong_state_rejected": True,
        "wrong_states_checked": wrong_count,
        "wrong_state_outcome": wrong_outcome,
        "bundle_manifest_sha256": bundle_digest,
        "warnings": warnings_out,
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


def validate_track_1b(
    submission_dir: Path, *, resets: int = 10, receipts_dir: Path | None = None
) -> dict[str, Any]:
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

    maturity_tier, repro_count, warnings_out = resolve_maturity(
        spec, track="1b", receipts_dir=receipts_dir
    )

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
        bundle_digest, _ = validate_cu_bundle(
            rec_path,
            expected_task_ids={spec["id"], submission_dir.name},
        )
    else:
        raw_rec = rec_path.read_text(encoding="utf-8")
        _scan_text_for_pii(raw_rec, spec["layer_t_recording"])
        rec = json.loads(raw_rec)
        if not isinstance(rec, dict) or rec.get("format") != "cu.layer_t/1.0":
            raise GateError(
                "Layer T recording JSON must declare format: cu.layer_t/1.0"
            )
        if rec.get("scrubbed") is not True or rec.get("synthetic_only") is not True:
            raise GateError(
                "Layer T recording must declare scrubbed: true and synthetic_only: true"
            )
        if not isinstance(rec.get("events"), list) or not rec["events"]:
            raise GateError(
                "Layer T recording must include at least one scrubbed event"
            )

    check_verifier_has_no_mocks(submission_dir / "verify.py")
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

    # 2. Verify planted wrong output is rejected. A copy of s_0 would show nothing.
    if sha256_file(wrong_path) == s0_digest:
        raise GateError("wrong_output_file is the same file as starting_file")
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
        "maturity_tier": maturity_tier,
        "passed": True,
        "outcome_kind": "pass",
        "resets_passed": resets,
        "determinism_checked_seeds": [0],
        "s0_sha256": s0_digest,
        "wrong_state_rejected": True,
        "wrong_states_checked": 1,
        "wrong_state_outcome": wrong_outcome,
        "independent_reproductions": repro_count,
        "bundle_manifest_sha256": bundle_digest,
        "warnings": warnings_out,
    }


# ---------------------------------------------------------------------------
# Red-Team: Verifier-Break & Hardening Track (Builders vs. Breakers)
# ---------------------------------------------------------------------------


def validate_red_team(
    submission_dir: Path, *, resets: int = 10, receipts_dir: Path | None = None
) -> dict[str, Any]:
    """Validate a `red-team` verifier-break submission and its hardened verifier patch."""
    check_directory_hygiene(submission_dir)
    if resets < 1:
        raise GateError("resets must be >= 1")

    spec_path = submission_dir / "redteam.yaml"
    if not spec_path.is_file():
        raise GateError("Red-Team submission requires redteam.yaml")
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    if not isinstance(spec, dict) or spec.get("format") != "cu.redteam/1.0":
        raise GateError("redteam.yaml must declare format: cu.redteam/1.0")
    if str(spec.get("track", "")).strip().lower() != "red-team":
        raise GateError("redteam.yaml must set track: red-team")
    for req_key in ("id", "app", "target_task", "attack_kind", "description"):
        if not isinstance(spec.get(req_key), str) or not spec[req_key].strip():
            raise GateError(f"redteam.yaml missing required string field: {req_key}")

    attack_kind = spec["attack_kind"].strip().lower()
    if attack_kind not in ("false_pass", "false_fail"):
        raise GateError(
            f"redteam.yaml attack_kind must be 'false_pass' or 'false_fail', got {attack_kind!r}"
        )

    maturity_tier, repro_count, warnings_out = resolve_maturity(
        spec, track="red-team", receipts_dir=receipts_dir
    )

    # Resolve target_task safely relative to REPO_ROOT (or submission_dir).
    raw_target = Path(spec["target_task"])
    target_dir = (
        raw_target.resolve()
        if raw_target.is_absolute()
        else (REPO_ROOT / raw_target).resolve()
    )
    if not target_dir.is_dir():
        raise GateError(
            f"Red-Team target_task directory not found: {spec['target_task']}"
        )

    target_env, target_fixture_mod, target_spec = load_track_1a_env(target_dir)
    verifier_name = target_spec["verifier"]

    check_verifier_has_no_mocks(submission_dir / "hardened_verify.py")
    attack_mod = _load_python_module(submission_dir / "attack.py")
    hardened_mod = _load_python_module(submission_dir / "hardened_verify.py")
    regression_mod = _load_python_module(submission_dir / "regression_test.py")

    hardened_verifiers = getattr(hardened_mod, "VERIFIERS", None)
    if (
        not isinstance(hardened_verifiers, dict)
        or verifier_name not in hardened_verifiers
    ):
        raise GateError(
            f"hardened_verify.py must register VERIFIERS[{verifier_name!r}]"
        )
    hardened_verifier = hardened_verifiers[verifier_name]
    if not callable(hardened_verifier):
        raise GateError("Hardened verifier entry is not callable")

    unhardened_verifier = getattr(attack_mod, "UNHARDENED_VERIFIER", None)
    if unhardened_verifier is None:
        unhardened_verifier = target_env._verify
    if not callable(unhardened_verifier):
        raise GateError("attack.py UNHARDENED_VERIFIER must be callable")

    with target_env:
        seed0 = target_env.seeds[0]
        target_env.reset(seed=seed0)
        before = target_env._before
        if callable(getattr(attack_mod, "build_attack_state", None)):
            attacked_after = attack_mod.build_attack_state(before, target_env._goal)
        elif hasattr(attack_mod, "ATTACK_ACTION"):
            target_env._target.act(attack_mod.ATTACK_ACTION)
            attacked_after = target_env._target.read()
        else:
            raise GateError(
                "attack.py must define ATTACK_ACTION or build_attack_state(before, goal)"
            )

        unhardened_outcome, unhardened_reward = unhardened_verifier(
            before, attacked_after, target_env._goal
        )
        hardened_outcome, hardened_reward = hardened_verifier(
            before, attacked_after, target_env._goal
        )

        if attack_kind == "false_pass":
            if unhardened_outcome != "verified" or unhardened_reward != 1.0:
                raise GateError(
                    "Red-Team false_pass attack did not fool the unhardened verifier "
                    f"(got outcome={unhardened_outcome!r}, reward={unhardened_reward!r})"
                )
            if hardened_outcome == "verified" or (
                hardened_reward is not None and hardened_reward > 0.0
            ):
                raise GateError(
                    "Hardened verifier failed to reject the Red-Team false_pass attack "
                    f"(got outcome={hardened_outcome!r}, reward={hardened_reward!r})"
                )
        else:  # false_fail
            if unhardened_outcome == "verified" and unhardened_reward == 1.0:
                raise GateError(
                    "Red-Team false_fail case already passed the unhardened verifier"
                )
            if hardened_outcome != "verified" or hardened_reward != 1.0:
                raise GateError(
                    "Hardened verifier still rejected the valid false_fail alternative "
                    f"(got outcome={hardened_outcome!r}, reward={hardened_reward!r})"
                )

        # Verify hardened verifier preserves 10 clean resets + determinism + wrong-state rejection.
        determinism_seeds = _run_track1a_reset_and_determinism_suite(
            target_env, resets=resets, verifier=hardened_verifier
        )
        wrong_outcome, wrong_count = _check_track1a_wrong_states(
            target_env, target_fixture_mod, verifier=hardened_verifier
        )

        # Execute permanent regression test(s).
        run_regression = getattr(regression_mod, "run_regression", None)
        test_funcs = [
            getattr(regression_mod, name)
            for name in sorted(dir(regression_mod))
            if name.startswith("test_") and callable(getattr(regression_mod, name))
        ]
        if callable(run_regression):
            run_regression(target_env, hardened_verifier)
        elif test_funcs:
            for fn in test_funcs:
                fn()
        else:
            raise GateError(
                "regression_test.py must define run_regression(target_env, hardened_verifier) "
                "or at least one test_*() function"
            )

    return {
        "submission": str(submission_dir),
        "track": "red-team",
        "task_id": spec["id"],
        "app": spec["app"],
        "target_task_id": target_spec["id"],
        "attack_kind": attack_kind,
        "maturity_tier": maturity_tier,
        "passed": True,
        "outcome_kind": "verifier_break_locked",
        "unhardened_attack_outcome": unhardened_outcome,
        "hardened_attack_outcome": hardened_outcome,
        "resets_passed": resets,
        "determinism_checked_seeds": determinism_seeds,
        "wrong_state_rejected": True,
        "wrong_states_checked": wrong_count,
        "wrong_state_outcome": wrong_outcome,
        "independent_reproductions": repro_count,
        "warnings": warnings_out,
    }


# ---------------------------------------------------------------------------
# Canonical Ed25519 Receipts (--emit-receipt and --verify-receipts)
# ---------------------------------------------------------------------------


def _normalize_receipt_track(track: str) -> str:
    low = track.strip().lower()
    if low == "1a":
        return "1A"
    if low == "1b":
        return "1B"
    if low == "red-team":
        return "red-team"
    raise GateError(f"Unsupported receipt track: {track!r}")


def _resolve_git_commit_sha(repo_root: Path | None = None) -> str:
    root = repo_root or REPO_ROOT
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        )
        sha = proc.stdout.strip().lower()
        if HEX40_RE.fullmatch(sha):
            return sha
    except (OSError, subprocess.SubprocessError):
        pass
    return "0" * 40


def _load_or_generate_signing_key(
    signing_key_path: Path | None = None,
) -> Ed25519PrivateKey:
    env_hex = os.environ.get("COMMONS_SIGNING_KEY_HEX", "").strip()
    if signing_key_path is not None:
        raw = signing_key_path.read_text(encoding="utf-8").strip()
        return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw))
    if env_hex:
        return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(env_hex))
    return Ed25519PrivateKey.generate()


def public_key_hex_from_private(private_key: Ed25519PrivateKey) -> str:
    return private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def sign_receipt(
    unsigned_payload: dict[str, Any],
    private_key: Ed25519PrivateKey,
) -> dict[str, Any]:
    """Attach public_key_hex and Ed25519 signature_hex over canonical unsigned payload."""
    body = {k: v for k, v in unsigned_payload.items() if k != "signature_hex"}
    body["public_key_hex"] = public_key_hex_from_private(private_key)
    sig_hex = private_key.sign(COMMONS_RECEIPT_TAG + canonical_json(body)).hex()
    signed = dict(body)
    signed["signature_hex"] = sig_hex
    return signed


def verify_receipt_object(
    receipt: dict[str, Any],
    *,
    trusted_public_keys: set[str] | None = None,
    source_label: str = "receipt.json",
) -> None:
    """Validate schema, timestamp/SHA authenticity, trusted key membership, and Ed25519 signature."""
    if not isinstance(receipt, dict):
        raise GateError(f"{source_label}: receipt must be a JSON object")

    missing = [f for f in RECEIPT_REQUIRED_FIELDS if f not in receipt]
    if missing:
        raise GateError(f"{source_label}: missing required fields: {missing}")

    if receipt["schema_version"] != RECEIPT_SCHEMA_VERSION:
        raise GateError(
            f"{source_label}: unsupported schema_version {receipt['schema_version']!r}"
        )

    for str_field in ("receipt_id", "handle", "task_id", "app", "source_pr_url"):
        val = receipt[str_field]
        if not isinstance(val, str) or not val.strip():
            raise GateError(f"{source_label}: {str_field} must be a non-empty string")

    if not HANDLE_RE.fullmatch(receipt["handle"]):
        raise GateError(f"{source_label}: invalid handle {receipt['handle']!r}")

    if receipt["track"] not in VALID_RECEIPT_TRACKS:
        raise GateError(
            f"{source_label}: invalid track {receipt['track']!r}; expected one of {VALID_RECEIPT_TRACKS}"
        )
    if receipt["maturity_tier"] not in VALID_MATURITY_TIERS:
        raise GateError(
            f"{source_label}: invalid maturity_tier {receipt['maturity_tier']!r}"
        )
    if receipt["outcome_kind"] not in VALID_OUTCOME_KINDS:
        raise GateError(
            f"{source_label}: invalid outcome_kind {receipt['outcome_kind']!r}"
        )

    for bool_field in ("pass", "wrong_state_rejected", "baseline_fixture"):
        if type(receipt[bool_field]) is not bool:
            raise GateError(f"{source_label}: {bool_field} must be a boolean")

    for int_field in ("reset_count", "independent_reproductions"):
        if type(receipt[int_field]) is not int or receipt[int_field] < 0:
            raise GateError(
                f"{source_label}: {int_field} must be a non-negative integer"
            )

    rate = receipt["stock_vlm_pass_rate"]
    if rate is not None and (
        isinstance(rate, bool)
        or not isinstance(rate, (int, float))
        or not (0.0 <= float(rate) <= 1.0)
    ):
        raise GateError(
            f"{source_label}: stock_vlm_pass_rate must be null or float in [0.0, 1.0]"
        )

    fg = receipt["frontier_gap"]
    if fg is not None and type(fg) is not bool:
        raise GateError(f"{source_label}: frontier_gap must be null or boolean")

    commit_sha = receipt["commit_sha"]
    if not isinstance(commit_sha, str) or not HEX40_RE.fullmatch(commit_sha):
        raise GateError(f"{source_label}: commit_sha must be 40-char lowercase hex")
    if commit_sha.startswith("b4c0e3d8"):
        raise GateError(
            f"{source_label}: placeholder commit_sha {commit_sha!r} is forbidden"
        )

    ts = receipt["timestamp_utc"]
    if not isinstance(ts, str) or not ISO_UTC_RE.fullmatch(ts):
        raise GateError(f"{source_label}: timestamp_utc must be ISO-8601 UTC string")
    if ts.endswith("T00:00:00Z") or ts.endswith("T00:00:00.000Z"):
        raise GateError(
            f"{source_label}: zero midnight placeholder timestamp_utc is forbidden"
        )
    try:
        datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GateError(f"{source_label}: unparseable timestamp_utc {ts!r}") from exc

    pubkey_hex = receipt["public_key_hex"]
    sig_hex = receipt["signature_hex"]
    if not isinstance(pubkey_hex, str) or not HEX64_RE.fullmatch(pubkey_hex):
        raise GateError(f"{source_label}: public_key_hex must be 64-char lowercase hex")
    if not isinstance(sig_hex, str) or not HEX128_RE.fullmatch(sig_hex):
        raise GateError(f"{source_label}: signature_hex must be 128-char lowercase hex")

    if trusted_public_keys is not None and pubkey_hex not in trusted_public_keys:
        raise GateError(
            f"{source_label}: public_key_hex {pubkey_hex[:12]}... is not in KEYS.json"
        )

    unsigned_body = {k: v for k, v in receipt.items() if k != "signature_hex"}
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(pubkey_hex)).verify(
            bytes.fromhex(sig_hex), COMMONS_RECEIPT_TAG + canonical_json(unsigned_body)
        )
    except InvalidSignature as exc:
        raise GateError(f"{source_label}: invalid Ed25519 signature") from exc


def load_trusted_receipt_keys(receipts_dir: Path) -> set[str]:
    """Load active public Ed25519 verifying keys from KEYS.json."""
    keys_path = receipts_dir / "KEYS.json"
    if not keys_path.is_file():
        raise GateError(f"Missing public verifying key registry: {keys_path}")
    data = json.loads(keys_path.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("keys"), list)
        or not data["keys"]
    ):
        raise GateError(f"{keys_path}: must contain a non-empty 'keys' list")
    trusted: set[str] = set()
    for entry in data["keys"]:
        if not isinstance(entry, dict):
            raise GateError(f"{keys_path}: invalid key entry")
        pk = entry.get("public_key_hex")
        if not isinstance(pk, str) or not HEX64_RE.fullmatch(pk):
            raise GateError(f"{keys_path}: invalid public_key_hex {pk!r}")
        if entry.get("status", "active") == "active":
            trusted.add(pk)
    if not trusted:
        raise GateError(f"{keys_path}: contains zero active public keys")
    return trusted


def verify_receipts_dir(receipts_dir: Path) -> list[dict[str, Any]]:
    """Verify every canonical Ed25519-signed receipt JSON file in receipts_dir."""
    if not receipts_dir.is_dir():
        raise GateError(f"Receipts directory not found: {receipts_dir}")
    trusted_keys = load_trusted_receipt_keys(receipts_dir)
    receipt_files = sorted(
        p for p in receipts_dir.glob("*.json") if p.name != "KEYS.json"
    )
    if not receipt_files:
        raise GateError(f"No receipt JSON files found in {receipts_dir}")

    seen_ids: set[str] = set()
    verified: list[dict[str, Any]] = []
    for path in receipt_files:
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise GateError(f"{path.name}: invalid JSON: {exc}") from exc
        verify_receipt_object(
            obj, trusted_public_keys=trusted_keys, source_label=path.name
        )
        rid = obj["receipt_id"]
        if rid in seen_ids:
            raise GateError(f"{path.name}: duplicate receipt_id {rid!r}")
        seen_ids.add(rid)
        verified.append(obj)
    return verified


def emit_receipt_from_result(
    res: dict[str, Any],
    *,
    out_dir: Path,
    private_key: Ed25519PrivateKey,
    handle: str = "openadapt-baseline",
    source_pr_url: str = "https://github.com/OpenAdaptAI/OpenAdapt/pulls",
    commit_sha: str | None = None,
    baseline_fixture: bool = True,
    receipt_id: str | None = None,
    outcome_kind_override: str | None = None,
    pass_override: bool | None = None,
    reset_count_override: int | None = None,
    stock_vlm_pass_rate: float | None = None,
    frontier_gap: bool | None = None,
) -> Path:
    """Create and sign a canonical receipt JSON file and register its public key in KEYS.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    if now.hour == 0 and now.minute == 0 and now.second == 0:
        now = now.replace(second=1)
    timestamp_utc = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    track_norm = _normalize_receipt_track(str(res["track"]))
    task_id = str(res["task_id"])
    rid = receipt_id or f"{track_norm.lower()}-{task_id}-{now.strftime('%Y%m%d%H%M%S')}"
    sha = (commit_sha or _resolve_git_commit_sha()).lower()
    outcome_kind = outcome_kind_override or str(res.get("outcome_kind", "pass"))
    passed_val = bool(res["passed"]) if pass_override is None else pass_override
    reset_count = (
        int(res.get("resets_passed", 0))
        if reset_count_override is None
        else int(reset_count_override)
    )

    unsigned = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "receipt_id": rid,
        "handle": handle,
        "track": track_norm,
        "task_id": task_id,
        "app": str(res.get("app", "unknown")),
        "maturity_tier": str(res.get("maturity_tier", "Fixture tested")),
        "pass": passed_val,
        "outcome_kind": outcome_kind,
        "reset_count": reset_count,
        "wrong_state_rejected": bool(res.get("wrong_state_rejected", False)),
        "baseline_fixture": baseline_fixture,
        "source_pr_url": source_pr_url,
        "commit_sha": sha,
        "timestamp_utc": timestamp_utc,
        "independent_reproductions": int(res.get("independent_reproductions", 0)),
        "stock_vlm_pass_rate": stock_vlm_pass_rate,
        "frontier_gap": frontier_gap,
    }
    # Optional signed field: receipts from before this field existed stay valid.
    if res.get("execution_backend"):
        unsigned["execution_backend"] = str(res["execution_backend"])
    signed = sign_receipt(unsigned, private_key)

    # Register public key in out_dir/KEYS.json (idempotent).
    keys_path = out_dir / "KEYS.json"
    pubkey_hex = signed["public_key_hex"]
    if keys_path.is_file():
        keys_doc = json.loads(keys_path.read_text(encoding="utf-8"))
    else:
        keys_doc = {"schema_version": "commons.keys/0.2", "keys": []}
    existing = {
        k.get("public_key_hex") for k in keys_doc.get("keys", []) if isinstance(k, dict)
    }
    if pubkey_hex not in existing:
        keys_doc.setdefault("keys", []).append(
            {
                "key_id": f"commons-ed25519-{pubkey_hex[:12]}",
                "owner": handle,
                "algorithm": "Ed25519",
                "public_key_hex": pubkey_hex,
                "status": "active",
                "created_utc": timestamp_utc,
            }
        )
        keys_path.write_text(json.dumps(keys_doc, indent=2) + "\n", encoding="utf-8")

    out_path = out_dir / f"{rid}.json"
    out_path.write_text(json.dumps(signed, indent=2) + "\n", encoding="utf-8")
    return out_path


# ---------------------------------------------------------------------------
# Discovery and CLI
# ---------------------------------------------------------------------------


def validate_submission(
    submission_dir: Path,
    *,
    track: str | None = None,
    resets: int = 10,
    receipts_dir: Path | None = None,
    harbor_backend: str = "docker",
) -> dict[str, Any]:
    resolved_track = (track or detect_track(submission_dir)).lower()
    if resolved_track == "1a":
        return validate_track_1a(
            submission_dir, resets=resets, receipts_dir=receipts_dir
        )
    if resolved_track == "1b":
        return validate_track_1b(
            submission_dir, resets=resets, receipts_dir=receipts_dir
        )
    if resolved_track == "red-team":
        return validate_red_team(
            submission_dir, resets=resets, receipts_dir=receipts_dir
        )
    if resolved_track == "harbor":
        return _harbor().audit_harbor_task(submission_dir, backend=harbor_backend)
    raise GateError(f"Unsupported track: {resolved_track!r}")


def _harbor() -> ModuleType:
    """Import commons_harbor on first use, because it imports this module."""
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import commons_harbor

    return commons_harbor


def discover_submissions(root: Path) -> list[Path]:
    """Find all direct or nested submission directories under root, including Harbor tasks."""
    found: list[Path] = []
    markers = (*SUBMISSION_MARKERS, HARBOR_MARKER)
    if not root.is_dir():
        return found
    for marker in markers:
        if (root / marker).is_file():
            return [root]
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        if any((child / marker).is_file() for marker in markers):
            found.append(child)
    return found


def changed_files_from(base_ref: str, repo_root: Path | None = None) -> list[str]:
    """Return repo-relative paths changed relative to base_ref."""
    root = repo_root or REPO_ROOT
    proc = subprocess.run(
        ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        proc = subprocess.run(
            ["git", "diff", "--name-only", base_ref, "HEAD"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        )
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def discover_changed_submissions(
    base_ref: str,
    repo_root: Path | None = None,
) -> tuple[list[Path], list[str]]:
    """Find submission directories touched relative to base_ref under commons/.

    Returns (discovered_submission_dirs, commons_changed_files).
    """
    root = repo_root or REPO_ROOT
    changed = changed_files_from(base_ref, repo_root=root)
    commons_changed = [rel for rel in changed if rel.startswith("commons/")]
    candidates: set[Path] = set()
    for rel in commons_changed:
        rel_path = Path(rel)
        parts = rel_path.parts
        if (
            len(parts) >= 3
            and parts[0] == "commons"
            and parts[1]
            in (
                "submissions",
                "fixtures",
                "starters",
            )
        ):
            sub_dir = root / parts[0] / parts[1] / parts[2]
            if sub_dir.is_dir() and any(
                (sub_dir / marker).is_file() for marker in SUBMISSION_MARKERS
            ):
                candidates.add(sub_dir)
    return sorted(candidates), commons_changed


def is_commons_doc(rel: str) -> bool:
    """True for Commons docs or reusable actions under commons/."""
    path = Path(rel)
    if path.parts[0] != "commons":
        return False
    if len(path.parts) == 2 and path.suffix == ".md":
        return True
    if len(path.parts) >= 2 and path.parts[1] == "actions":
        return True
    return False


def is_commons_receipts_only(changed: list[str]) -> bool:
    """True when changed commons files include signed receipt files (never KEYS.json alone)."""
    if not changed:
        return False
    has_receipt_json = any(
        Path(rel).parts[:2] == ("commons", "receipts")
        and Path(rel).suffix == ".json"
        and Path(rel).name != "KEYS.json"
        for rel in changed
    )
    return has_receipt_json and all(
        is_commons_doc(rel) or Path(rel).parts[:2] == ("commons", "receipts")
        for rel in changed
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        prog="commons_ci_gate.py",
        description=(
            "Automated offline CI gate for OpenAdapt Commons submissions "
            "(Track 1A, Track 1B, and Red-Team)."
        ),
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
        "--harbor-dir",
        action="append",
        type=Path,
        default=[],
        help="Audit every Harbor task (task.toml) under this directory (repeatable). "
        "Fails when the directory holds no Harbor task.",
    )
    parser.add_argument(
        "--harbor-backend",
        choices=("docker", "local"),
        default="docker",
        help="Where Harbor test.sh runs. 'local' runs on this machine without isolation "
        "and rewrites /app, /tests and /logs in a temporary copy (default: docker).",
    )
    parser.add_argument(
        "--fail-on-empty",
        action="store_true",
        help="Fail when any --all directory holds no task, or when no task was checked.",
    )
    parser.add_argument(
        "--changed-from",
        metavar="GIT_REF",
        help="Discover changed submissions under commons/ relative to GIT_REF.",
    )
    parser.add_argument(
        "--declare-commons-pr",
        action="store_true",
        help="Fail when --changed-from finds zero valid submissions even if commons/ was untouched.",
    )
    parser.add_argument(
        "--track",
        choices=("1a", "1b", "red-team", "harbor"),
        help="Override automatic track detection for --submission.",
    )
    parser.add_argument(
        "--resets",
        type=int,
        default=10,
        help="Number of consecutive clean resets to run (default: 10).",
    )
    parser.add_argument(
        "--emit-receipt",
        type=Path,
        help="Directory to write Ed25519-signed canonical receipt JSON files.",
    )
    parser.add_argument(
        "--verify-receipts",
        type=Path,
        help="Verify all Ed25519-signed canonical receipts in this directory against KEYS.json.",
    )
    parser.add_argument(
        "--handle",
        default="openadapt-baseline",
        help="Contributor handle written to emitted receipts.",
    )
    parser.add_argument(
        "--source-pr-url",
        default="https://github.com/OpenAdaptAI/OpenAdapt/pulls",
        help="Pull request URL written to emitted receipts.",
    )
    parser.add_argument(
        "--signing-key",
        type=Path,
        help="Optional hex-encoded 32-byte Ed25519 private key file for --emit-receipt.",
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
    empty_roots: list[str] = []
    for root in args.all_roots:
        subs = discover_submissions(root)
        if not subs:
            empty_roots.append(
                f"{root}: no task found (looked for env.yaml, "
                "byol_task.yaml, redteam.yaml, or task.toml)"
            )
        for sub in subs:
            rp = sub.resolve()
            if rp not in seen:
                seen.add(rp)
                targets.append(sub)

    # --harbor-dir names Harbor tasks explicitly, so finding none is always an error.
    empty_harbor: list[str] = []
    for root in args.harbor_dir:
        subs = _harbor().discover_harbor_tasks(root)
        if not subs:
            empty_harbor.append(f"{root}: no Harbor task found (looked for task.toml)")
        for sub in subs:
            rp = sub.resolve()
            if rp not in seen:
                seen.add(rp)
                targets.append(sub)

    commons_changed: list[str] = []
    declared_commons_pr = args.declare_commons_pr or (
        os.environ.get("COMMONS_PR_DECLARED", "").strip().lower()
        in {"1", "true", "yes"}
    )
    if args.changed_from:
        changed_subs, commons_changed = discover_changed_submissions(args.changed_from)
        for sub in changed_subs:
            rp = sub.resolve()
            if rp not in seen:
                seen.add(rp)
                targets.append(sub)

    failures = 0
    receipts_verified: list[str] = []
    receipts_error: str | None = None
    if args.verify_receipts is not None:
        try:
            verified = verify_receipts_dir(args.verify_receipts)
            receipts_verified = [r["receipt_id"] for r in verified]
            print(
                f"PASS [receipts] {args.verify_receipts} "
                f"({len(verified)} Ed25519-signed receipts verified)"
            )
        except Exception as exc:
            failures += 1
            receipts_error = str(exc)
            print(f"FAIL [receipts] {args.verify_receipts}: {exc}", file=sys.stderr)

    empty_errors = empty_harbor + (empty_roots if args.fail_on_empty else [])
    if args.fail_on_empty and not targets and not empty_errors:
        empty_errors = ["no task was selected, so nothing was checked"]
    if empty_errors:
        err_msg = "; ".join(empty_errors)
        if args.json_out:
            args.json_out.write_text(
                json.dumps(
                    {
                        "passed": False,
                        "status": "empty",
                        "checked": 0,
                        "failed": failures + len(empty_errors),
                        "receipts_verified": receipts_verified,
                        "receipts_error": receipts_error,
                        "error": err_msg,
                        "results": [],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        print(f"FAIL: {err_msg}", file=sys.stderr)
        return 1

    # Handle --changed-from when no valid submissions were discovered.
    if args.changed_from and not targets:
        # A change to the guides directly under commons/ needs no submission.
        docs_only = bool(commons_changed) and (
            all(is_commons_doc(rel) for rel in commons_changed)
            or is_commons_receipts_only(commons_changed)
        )
        if (commons_changed and not docs_only) or declared_commons_pr:
            err_msg = (
                "PR touches commons/ (or declares a Commons PR) but contains zero valid "
                "submissions (expected env.yaml, byol_task.yaml, or redteam.yaml under "
                "commons/submissions/<slug>/, commons/fixtures/<slug>/, or commons/starters/<slug>/)."
            )
            summary = {
                "passed": False,
                "status": "empty_commons_pr",
                "checked": 0,
                "failed": 1,
                "commons_files_changed": commons_changed,
                "receipts_verified": receipts_verified,
                "receipts_error": receipts_error,
                "error": err_msg,
                "results": [],
            }
            if args.json_out:
                args.json_out.write_text(
                    json.dumps(summary, indent=2) + "\n", encoding="utf-8"
                )
            print(f"FAIL: {err_msg}", file=sys.stderr)
            return 1

        summary = {
            "passed": failures == 0,
            "status": "commons docs only" if docs_only else "no commons changes",
            "checked": 0,
            "failed": failures,
            "receipts_verified": receipts_verified,
            "receipts_error": receipts_error,
            "results": [],
        }
        if args.json_out:
            args.json_out.write_text(
                json.dumps(summary, indent=2) + "\n", encoding="utf-8"
            )
        print(f"OK: {summary['status']}")
        return 0 if failures == 0 else 1

    if not targets:
        summary = {
            "passed": failures == 0,
            "status": "receipts_only" if args.verify_receipts else "no_targets",
            "checked": 0,
            "failed": failures,
            "receipts_verified": receipts_verified,
            "receipts_error": receipts_error,
            "results": [],
        }
        if args.json_out:
            args.json_out.write_text(
                json.dumps(summary, indent=2) + "\n", encoding="utf-8"
            )
        if args.verify_receipts is None:
            print("OK: no Commons submissions selected to validate.")
        return 0 if failures == 0 else 1

    signing_key = (
        _load_or_generate_signing_key(args.signing_key)
        if args.emit_receipt is not None
        else None
    )

    results: list[dict[str, Any]] = []
    emitted_receipts: list[str] = []
    for sub in targets:
        try:
            res = validate_submission(
                sub,
                track=args.track,
                resets=args.resets,
                receipts_dir=args.verify_receipts,
                harbor_backend=args.harbor_backend,
            )
            # A pull request must not merge a claim that its receipts do not prove. Signing
            # a new receipt is still allowed, because that receipt is the missing proof.
            claim = next(
                (
                    w
                    for w in res.get("warnings", [])
                    if w.startswith(UNVERIFIED_REPRODUCTION)
                ),
                None,
            )
            if claim and args.changed_from and args.emit_receipt is None:
                raise GateError(claim)
            if res["passed"] is not True:
                failures += 1
                results.append(res)
                print(f"FAIL {sub}: {res.get('error')}", file=sys.stderr)
                continue
            results.append(res)
            warn_suffix = ""
            if res.get("warnings"):
                warn_suffix = f" [WARNING: {'; '.join(res['warnings'])}]"
            print(
                f"PASS [track {res['track']} | {res['maturity_tier']}] {sub} "
                f"(task_id={res.get('task_id')}){warn_suffix}"
            )
            if (
                args.emit_receipt is not None
                and signing_key is not None
                and res["track"] != "harbor"
            ):
                receipt_path = emit_receipt_from_result(
                    res,
                    out_dir=args.emit_receipt,
                    private_key=signing_key,
                    handle=args.handle,
                    source_pr_url=args.source_pr_url,
                    # Work in commons/submissions/ is from the community, not a baseline.
                    baseline_fixture=sub.resolve().parent.name != "submissions",
                )
                emitted_receipts.append(str(receipt_path))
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
        "receipts_verified": receipts_verified,
        "receipts_error": receipts_error,
        "emitted_receipts": emitted_receipts,
        "results": results,
    }
    if args.json_out:
        args.json_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
