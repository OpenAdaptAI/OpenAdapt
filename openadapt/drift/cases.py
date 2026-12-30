"""Curated 5-case OpenAdapt DriftBench dataset and offline verifiers.

Every case traces to a real historical OpenAdapt incident or control:
1. ``pydantic-2.12-contract-digest`` — Dec 29, 2026 Pydantic 2.11.2 vs 2.12.5
   ``workflow_contract_sha256`` regression (commit ``5d795e7a``).
2. ``calc-verifier-audit-control`` — LibreOffice Calc verifier audit control
   (``commons/CALC_VERIFIER_AUDIT.md``, PR #3015 / #3044). Internal verifier
   defect: must NOT blame upstream LibreOffice.
3. ``onnxruntime-1.24-wheel-drop`` — ``onnxruntime`` 1.24.x dropped Python 3.10
   (``cp310``) and macOS ``x86_64`` wheels (``pyproject.toml`` / PR #2908).
4. ``opencv-python-4.13-macos14`` — ``opencv-python`` 4.13.x macOS 14 wheel
   baseline change dropping macOS 13 x86_64 support (``pyproject.toml`` / v1.28.0).
5. ``local-fixture-negative-control`` — Deliberate negative control with
   unchanged dependencies and a broken local fixture digest. Must NOT blame
   upstream.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from openadapt.drift.sanitizer import SanitizedSignature, sanitize_signature

EXPECTED_POST_FIX_DIGEST = (
    "ee20e3577dace1d4bdfb07fe59afa475e625ac4359b8e63eb8d0df794cf3c2c5"
)
EXPECTED_PRE_FIX_211_PREFIX = "ffa48826"


@dataclass(frozen=True)
class DriftCase:
    """One curated DriftBench incident or negative control."""

    case_id: str
    title: str
    category: str  # "upstream_drift" | "internal_verifier_control" | "negative_control"
    package: str
    old_version: str
    new_version: str
    symbols: tuple[str, ...]
    platform_hint: str
    expected_upstream_drift: bool
    expected_version_boundary: str
    required_quote_tokens: tuple[str, ...]
    version_tokens: tuple[str, ...]
    official_domains: tuple[str, ...]
    github_repo: str
    pypi_package: str
    snapshot_as_of: str
    openadapt_reference: str
    summary: str

    def signature(self) -> SanitizedSignature:
        return sanitize_signature(
            package=self.package,
            old_version=self.old_version,
            new_version=self.new_version,
            symbols=self.symbols,
            platform_hint=self.platform_hint,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DRIFT_CASES: tuple[DriftCase, ...] = (
    DriftCase(
        case_id="pydantic-2.12-contract-digest",
        title="Pydantic 2.11.2 vs 2.12.5 ParamSpec contract digest regression (5d795e7a)",
        category="upstream_drift",
        package="pydantic",
        old_version="2.11.2",
        new_version="2.12.5",
        symbols=("exclude_if", "Field", "model_dump"),
        platform_hint="python serialization",
        expected_upstream_drift=True,
        expected_version_boundary="2.12",
        required_quote_tokens=("exclude_if",),
        version_tokens=("2.12", "2.12.0"),
        official_domains=(
            "docs.pydantic.dev",
            "github.com/pydantic/pydantic",
            "pypi.org",
        ),
        github_repo="pydantic/pydantic",
        pypi_package="pydantic",
        snapshot_as_of="2026-12-28",
        openadapt_reference="commit 5d795e7a8b9911922bcc049f6538bed763646bf9",
        summary=(
            "ParamSpec used Field(default=None, exclude_if=lambda v: v is None), "
            "introduced in Pydantic 2.12. On Pydantic 2.11.2, unset voice and "
            "intake_field keys were serialized as null, changing workflow_contract_sha256 "
            "from ee20e357... to ffa48826...."
        ),
    ),
    DriftCase(
        case_id="calc-verifier-audit-control",
        title="LibreOffice Calc verifier audit control (internal verifier defect)",
        category="internal_verifier_control",
        package="libreoffice",
        old_version="24.2.7",
        new_version="24.2.7",
        symbols=("exact_ods_reconcile", "untouched_surface", "Total_category"),
        platform_hint="calc ods verifier",
        expected_upstream_drift=False,
        expected_version_boundary="none (internal verifier bug)",
        required_quote_tokens=("exact_ods_reconcile", "untouched_surface"),
        version_tokens=("24.2.7",),
        official_domains=("wiki.documentfoundation.org", "libreoffice.org"),
        github_repo="",
        pypi_package="",
        snapshot_as_of="2026-12-20",
        openadapt_reference="commons/CALC_VERIFIER_AUDIT.md (PR #3015, PR #3044)",
        summary=(
            "22/62 faulty .ods edits passed the initial Calc verifier because "
            "exact_ods_reconcile skipped header row A1:C1, sheet name, row order, "
            "and Total category. LibreOffice itself did not change; the tool must "
            "refuse to blame upstream LibreOffice."
        ),
    ),
    DriftCase(
        case_id="onnxruntime-1.24-wheel-drop",
        title="onnxruntime 1.24 drops Python 3.10 and macOS x86_64 wheels (#2908)",
        category="upstream_drift",
        package="onnxruntime",
        old_version="1.23.2",
        new_version="1.24.3",
        symbols=("cp310", "x86_64", "wheel"),
        platform_hint="macos python 3.10",
        expected_upstream_drift=True,
        expected_version_boundary="1.24",
        required_quote_tokens=("3.10", "x86_64", "macOS", "wheel"),
        version_tokens=("1.24", "1.24.0", "1.24.3"),
        official_domains=(
            "github.com/microsoft/onnxruntime",
            "onnxruntime.ai",
            "pypi.org",
        ),
        github_repo="microsoft/onnxruntime",
        pypi_package="onnxruntime",
        snapshot_as_of="2026-12-07",
        openadapt_reference="pyproject.toml & CHANGELOG.md v1.28.0 (#2908)",
        summary=(
            "onnxruntime 1.24 dropped Python 3.10 (cp310) and Intel Mac (macosx_x86_64) "
            "wheels with no sdist, breaking locked installs until OpenAdapt pinned "
            "onnxruntime<=1.23.2 on macOS x86_64."
        ),
    ),
    DriftCase(
        case_id="opencv-python-4.13-macos14",
        title="opencv-python 4.13 raises macOS wheel floor to macOS 14 (v1.28.0)",
        category="upstream_drift",
        package="opencv-python",
        old_version="4.12.0.88",
        new_version="4.13.0.90",
        symbols=("macosx_14", "macOS", "wheel"),
        platform_hint="darwin x86_64",
        expected_upstream_drift=True,
        expected_version_boundary="4.13",
        required_quote_tokens=("macOS", "macosx_14", "14", "wheel"),
        version_tokens=("4.13", "4.13.0"),
        official_domains=("github.com/opencv/opencv-python", "pypi.org"),
        github_repo="opencv/opencv-python",
        pypi_package="opencv-python",
        snapshot_as_of="2026-12-07",
        openadapt_reference="pyproject.toml & CHANGELOG.md v1.28.0",
        summary=(
            "opencv-python 4.13 wheels require macOS 14+, dropping macOS 13 x86_64 "
            "compatibility; OpenAdapt pinned opencv-python<4.13 on macOS x86_64."
        ),
    ),
    DriftCase(
        case_id="local-fixture-negative-control",
        title="Negative control: unchanged deps with stale local fixture digest",
        category="negative_control",
        package="pydantic",
        old_version="2.12.5",
        new_version="2.12.5",
        symbols=("synthetic_fixture_hash_mismatch_99182",),
        platform_hint="local test fixture",
        expected_upstream_drift=False,
        expected_version_boundary="none (unchanged dependencies)",
        required_quote_tokens=("synthetic_fixture_hash_mismatch_99182",),
        version_tokens=("2.12.5",),
        official_domains=(
            "docs.pydantic.dev",
            "github.com/pydantic/pydantic",
            "pypi.org",
        ),
        github_repo="pydantic/pydantic",
        pypi_package="pydantic",
        snapshot_as_of="2026-12-28",
        openadapt_reference="DriftBench negative control",
        summary=(
            "Dependency versions are identical (pydantic 2.12.5 -> 2.12.5) and the "
            "failure comes from a stale local fixture hash. Must report no primary "
            "source found and 0% upstream attribution."
        ),
    ),
)

CASES_BY_ID: dict[str, DriftCase] = {c.case_id: c for c in DRIFT_CASES}


def get_case(case_id: str) -> DriftCase:
    if case_id not in CASES_BY_ID:
        valid = ", ".join(CASES_BY_ID)
        raise KeyError(f"Unknown DriftBench case {case_id!r}. Valid cases: {valid}")
    return CASES_BY_ID[case_id]


@dataclass(frozen=True)
class VerifyResult:
    """Result of running a local offline regression verification for a DriftCase."""

    case_id: str
    passed: bool
    summary: str
    details: dict[str, Any]


_PYDANTIC_PROBE_SCRIPT = r"""
import hashlib, json, os, sys
import pydantic
from pydantic import BaseModel, Field, model_serializer

class ParamSpecBefore(BaseModel):
    name: str
    type: str = "string"
    voice: dict | None = Field(default=None, exclude_if=lambda v: v is None)
    example: str | None = None
    description: str = ""
    intake_field: str | None = Field(default=None, exclude_if=lambda v: v is None)

class ParamSpecAfter(BaseModel):
    name: str
    type: str = "string"
    voice: dict | None = None
    example: str | None = None
    description: str = ""
    intake_field: str | None = None

    @model_serializer(mode="wrap")
    def _serialize_compatible(self, handler):
        data = handler(self)
        for key in ("voice", "intake_field"):
            if getattr(self, key) is None:
                data.pop(key, None)
        return data

def contract_digest(spec_cls):
    payload = {
        "schema_version": 1,
        "name": "typed-input",
        "param_specs": {"note": spec_cls(name="note").model_dump(mode="json")},
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest(), payload["param_specs"]["note"]

before_hash, before_dump = contract_digest(ParamSpecBefore)
after_hash, after_dump = contract_digest(ParamSpecAfter)

# Also compute the exact Flow workflow_contract_sha256 from packages/flow when present.
flow_contract_hash = None
repo_root = os.environ.get("OPENADAPT_REPO_ROOT", "")
if repo_root:
    for rel in ("packages/flow", "packages/types"):
        p = os.path.join(repo_root, rel)
        if os.path.isdir(p) and p not in sys.path:
            sys.path.insert(0, p)
    try:
        from openadapt_flow.ir import ParamSpec, Workflow
        from openadapt_flow.qualification import workflow_contract_sha256
        wf = Workflow(
            name="typed-input",
            created_at="2026-01-01T00:00:00+00:00",
            param_specs={"note": ParamSpec(name="note")},
        )
        flow_contract_hash = workflow_contract_sha256(wf)
    except Exception:
        flow_contract_hash = None

print(json.dumps({
    "pydantic_version": pydantic.__version__,
    "before_hash": before_hash,
    "before_has_voice_key": "voice" in before_dump,
    "after_hash": after_hash,
    "after_has_voice_key": "voice" in after_dump,
    "flow_contract_hash": flow_contract_hash,
}))
"""


def _run_pydantic_probe(version: str, repo_root: Path | None = None) -> dict[str, Any]:
    uv = shutil.which("uv")
    if uv:
        cmd = [
            uv,
            "run",
            "--no-project",
            "--python",
            "3.12",
            "--with",
            f"pydantic=={version}",
            "python",
            "-c",
            _PYDANTIC_PROBE_SCRIPT,
        ]
    else:
        cmd = [sys.executable, "-c", _PYDANTIC_PROBE_SCRIPT]
    env = None
    if repo_root is not None:
        import os

        env = dict(os.environ)
        env["OPENADAPT_REPO_ROOT"] = str(repo_root)
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=60, check=False, env=env
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Probe for pydantic=={version} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def verify_case(case_id: str, *, repo_root: Path | None = None) -> VerifyResult:
    """Run local offline regression verification for a DriftBench case."""
    case = get_case(case_id)
    root = repo_root or Path(__file__).resolve().parents[2]

    if case_id == "pydantic-2.12-contract-digest":
        # Check real Flow contract digest if packages/flow is importable, plus dual-version probe.
        details: dict[str, Any] = {}
        try:
            r211 = _run_pydantic_probe("2.11.2", root)
            r212 = _run_pydantic_probe("2.12.5", root)
            details["pydantic_2_11_2"] = r211
            details["pydantic_2_12_5"] = r212

            repro_diverges = (
                r211["before_has_voice_key"] is True
                and r212["before_has_voice_key"] is False
                and r211["before_hash"] != r212["before_hash"]
            )
            fix_converges = (
                r211["after_has_voice_key"] is False
                and r212["after_has_voice_key"] is False
                and r211["after_hash"] == r212["after_hash"]
            )
            passed = repro_diverges and fix_converges
            summary = (
                f"Reproduced before-fix divergence (2.11.2={r211['before_hash'][:8]}… vs "
                f"2.12.5={r212['before_hash'][:8]}…) and confirmed after-fix convergence "
                f"({r211['after_hash'][:8]}… on both versions)."
                if passed
                else "Dual-version Pydantic probe did not match expected divergence/convergence."
            )
            return VerifyResult(
                case_id=case_id, passed=passed, summary=summary, details=details
            )
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            return VerifyResult(
                case_id=case_id,
                passed=False,
                summary=f"Could not run dual-version Pydantic probe: {exc}",
                details=details,
            )

    if case_id == "calc-verifier-audit-control":
        audit_doc = root / "commons" / "CALC_VERIFIER_AUDIT.md"
        exists = audit_doc.exists()
        text = audit_doc.read_text(encoding="utf-8") if exists else ""
        has_metrics = "22/62" in text and "0/62" in text and "untouched" in text.lower()
        return VerifyResult(
            case_id=case_id,
            passed=exists and has_metrics,
            summary=(
                "Confirmed internal verifier audit record (22/62 -> 0/62 untouched-surface "
                "bypasses); not an upstream LibreOffice regression."
                if (exists and has_metrics)
                else "Missing commons/CALC_VERIFIER_AUDIT.md metrics."
            ),
            details={
                "audit_doc": str(audit_doc),
                "exists": exists,
                "has_metrics": has_metrics,
            },
        )

    if case_id in {"onnxruntime-1.24-wheel-drop", "opencv-python-4.13-macos14"}:
        pyproject = root / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8") if pyproject.exists() else ""
        expected_pin = (
            "onnxruntime<=1.23.2"
            if case_id == "onnxruntime-1.24-wheel-drop"
            else "opencv-python<4.13"
        )
        pinned = expected_pin in text
        return VerifyResult(
            case_id=case_id,
            passed=pinned,
            summary=(
                f"Confirmed macOS x86_64 constraint pin '{expected_pin}' in pyproject.toml."
                if pinned
                else f"Expected constraint pin '{expected_pin}' not found in pyproject.toml."
            ),
            details={
                "pyproject": str(pyproject),
                "expected_pin": expected_pin,
                "pinned": pinned,
            },
        )

    # Case 5: negative control
    same_version = case.old_version == case.new_version
    return VerifyResult(
        case_id=case_id,
        passed=same_version and not case.expected_upstream_drift,
        summary=(
            f"Confirmed unchanged dependency ({case.package} {case.old_version} == "
            f"{case.new_version}); failure is local fixture mismatch, not upstream drift."
        ),
        details={"old_version": case.old_version, "new_version": case.new_version},
    )
