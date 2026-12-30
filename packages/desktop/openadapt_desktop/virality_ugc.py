"""Shareable workflow packages and compatibility snapshots.

Both are built from allowlisted fields, never from "redacted recordings":

1. Workflow package (.openadapt-pkg.json): step kinds, generic UI labels,
   declared input names, approval gates and verification checks. An export
   that holds a personal value, a user path, a secret or a script is refused.
2. Compatibility snapshot: opt-in hardware, remote-desktop client and model
   pass/stop rates, with no hostname, username or client data.

The period proof report lives in ``work_request``. It reads run records, so
nothing here renders counts that a caller supplies.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from openadapt_desktop.hardware_probe import detect_host_hardware
from openadapt_desktop.vertical_packs import CARD, DOB, MEMBER_ID, MRN, PHONE

PACKAGE_SCHEMA_VERSION = "openadapt.workflow-package/v1"

_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("phone", re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)")),
    ("ipv4", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("win_user_path", re.compile(r"[A-Za-z]:\\Users\\[^\\\s]+", re.IGNORECASE)),
    ("mac_user_path", re.compile(r"/Users/[^/\s]+")),
    (
        "bearer_secret",
        re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{10,}\.)"),
    ),
)

_ALLOWED_STEP_KINDS = frozenset(
    {"click", "type_input", "select", "wait_visible", "verify_text", "approval_gate", "navigate"}
)
_DISALLOWED_SCRIPT_RE = re.compile(
    r"(?i)(?:powershell|cmd\.exe|bash\s+-c|curl\s+|wget\s+|invoke-expression|<script)"
)


def scan_for_pii(value: Any, prefix: str = "") -> list[str]:
    """Recursively scan a JSON-like structure for PII or secret patterns."""
    hits: list[str] = []
    if isinstance(value, str):
        for label, pattern in _PII_PATTERNS:
            if pattern.search(value):
                hits.append(f"{prefix or 'field'}:{label}")
        for scrubber in (PHONE, DOB, MRN, MEMBER_ID, CARD):
            hit = f"{prefix or 'field'}:{scrubber.label.lower()}"
            if hit not in hits and scrubber.spans(value):
                hits.append(hit)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            hits.extend(scan_for_pii(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            hits.extend(scan_for_pii(item, f"{prefix}[{i}]"))
    return hits


def export_workflow_package(
    *,
    title: str,
    category: str,
    target_app: str,
    target_preset: str = "windows_app",
    author_handle: str = "community",
    steps: Sequence[Mapping[str, Any]] = (),
    inputs: Sequence[Mapping[str, Any]] = (),
    verification_checks: Sequence[str] = (),
) -> dict[str, Any]:
    """Build an allowlist-only shareable workflow package (.openadapt-pkg.json)."""
    clean_steps: list[dict[str, Any]] = []
    approval_gates = 0
    for step in steps:
        kind = str(step.get("kind") or "click").strip().lower()
        if kind not in _ALLOWED_STEP_KINDS:
            return {"ok": False, "error": f"Disallowed step kind for sharing: {kind}"}
        label = str(step.get("generic_label") or "").strip()
        if not label or _DISALLOWED_SCRIPT_RE.search(label):
            return {
                "ok": False,
                "error": "Step generic_label is empty or contains disallowed script content.",
            }
        req_approval = bool(step.get("requires_approval", False)) or kind == "approval_gate"
        if req_approval:
            approval_gates += 1
        clean_steps.append(
            {
                "kind": kind,
                "generic_label": label[:120],
                "requires_approval": req_approval,
            }
        )

    clean_inputs: list[dict[str, str]] = []
    for inp in inputs:
        name = str(inp.get("name") or "").strip()
        if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]{0,47}$", name):
            return {"ok": False, "error": f"Invalid input field name: {name}"}
        clean_inputs.append(
            {
                "name": name,
                "description": str(inp.get("description") or "").strip()[:160],
                "example_synthetic": str(inp.get("example_synthetic") or "").strip()[:120],
            }
        )

    clean_checks = [str(c).strip()[:160] for c in verification_checks if str(c).strip()]
    if any(_DISALLOWED_SCRIPT_RE.search(c) for c in clean_checks):
        return {"ok": False, "error": "Verification check contains disallowed script content."}

    pkg = {
        "schema_version": PACKAGE_SCHEMA_VERSION,
        "title": str(title or "").strip()[:100],
        "category": str(category or "IT Support").strip()[:60],
        "target_app": str(target_app or "").strip()[:80],
        "target_preset": str(target_preset or "windows_app").strip()[:40],
        "author_handle": str(author_handle or "community").strip()[:48],
        "approval_gates_count": approval_gates,
        "requires_dry_run_on_import": True,
        "steps": clean_steps,
        "inputs": clean_inputs,
        "verification_checks": clean_checks,
    }
    if not pkg["title"] or not pkg["target_app"] or not clean_steps:
        return {"ok": False, "error": "title, target_app, and at least one step are required."}

    pii_hits = scan_for_pii(pkg)
    if pii_hits:
        return {
            "ok": False,
            "error": "Blocked package export: potential PII, user path, or secret detected.",
            "pii_hits": pii_hits,
        }
    return {"ok": True, "package": pkg, "json": json.dumps(pkg, indent=2)}


def validate_workflow_package(raw_package: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an untrusted community workflow package before local dry-run import."""
    if raw_package.get("schema_version") != PACKAGE_SCHEMA_VERSION:
        return {
            "ok": False,
            "error": f"Unsupported schema_version: {raw_package.get('schema_version')}",
        }
    res = export_workflow_package(
        title=str(raw_package.get("title") or ""),
        category=str(raw_package.get("category") or "IT Support"),
        target_app=str(raw_package.get("target_app") or ""),
        target_preset=str(raw_package.get("target_preset") or "windows_app"),
        author_handle=str(raw_package.get("author_handle") or "community"),
        steps=raw_package.get("steps") if isinstance(raw_package.get("steps"), list) else [],
        inputs=raw_package.get("inputs") if isinstance(raw_package.get("inputs"), list) else [],
        verification_checks=(
            raw_package.get("verification_checks")
            if isinstance(raw_package.get("verification_checks"), list)
            else []
        ),
    )
    if not res.get("ok"):
        return res
    pkg = dict(res["package"])
    # Enforce untrusted-import safety regardless of what the package claimed.
    pkg["requires_dry_run_on_import"] = True
    return {"ok": True, "package": pkg, "untrusted_import_requires_dry_run": True}


def build_compatibility_snapshot(
    *,
    vdi_client: str,
    dpi_scale: float,
    ollama_model: str,
    runs_total: int,
    verified_runs: int,
    approval_stops: int,
    disk_path: Path | None = None,
) -> dict[str, Any]:
    """Build a 100% anonymous hardware + VDI compatibility record (no hostname/username)."""
    hw = detect_host_hardware(model_storage_path=disk_path)
    total = max(0, int(runs_total))
    verified = max(0, int(verified_runs))
    stops = max(0, int(approval_stops))
    snapshot = {
        "schema_version": "openadapt.compat-report/v1",
        "os": hw.os_name,
        "arch": hw.arch,
        "unified_memory": hw.unified_memory,
        "ram_gb": round(hw.ram_total_gb, 1) if hw.ram_total_gb is not None else None,
        "gpu_vram_gb": round(hw.gpu_vram_gb, 1) if hw.gpu_vram_gb is not None else None,
        "gpu_name": hw.gpu_name,
        "vdi_client": str(vdi_client or "windows_app").strip()[:40],
        "dpi_scale": round(float(dpi_scale or 1.0), 2),
        "ollama_model": str(ollama_model or "none").strip()[:80],
        "runs_total": total,
        "pass_rate": round(verified / total, 3) if total else 0.0,
        "stop_rate": round(stops / total, 3) if total else 0.0,
    }
    return {"ok": True, "snapshot": snapshot}


def virality_ugc_handlers(dispatcher: Any) -> dict[str, Callable[..., dict[str, Any]]]:
    """IPC handlers for shareable workflow packages and compatibility snapshots."""

    def export_shareable_workflow_package(**params: Any) -> dict[str, Any]:
        return export_workflow_package(
            title=str(params.get("title") or ""),
            category=str(params.get("category") or "IT Support"),
            target_app=str(params.get("target_app") or ""),
            target_preset=str(params.get("target_preset") or "windows_app"),
            author_handle=str(params.get("author_handle") or "community"),
            steps=params.get("steps") if isinstance(params.get("steps"), list) else [],
            inputs=params.get("inputs") if isinstance(params.get("inputs"), list) else [],
            verification_checks=(
                params.get("verification_checks")
                if isinstance(params.get("verification_checks"), list)
                else []
            ),
        )

    def import_shareable_workflow_package(**params: Any) -> dict[str, Any]:
        raw = params.get("package")
        if not isinstance(raw, Mapping):
            return {"ok": False, "error": "package must be a JSON object."}
        return validate_workflow_package(raw)

    def get_compatibility_snapshot(**params: Any) -> dict[str, Any]:
        return build_compatibility_snapshot(
            vdi_client=str(params.get("vdi_client") or "windows_app"),
            dpi_scale=float(params.get("dpi_scale") or 1.0),
            ollama_model=str(params.get("ollama_model") or "none"),
            runs_total=int(params.get("runs_total") or 0),
            verified_runs=int(params.get("verified_runs") or 0),
            approval_stops=int(params.get("approval_stops") or 0),
            disk_path=dispatcher.config.data_dir,
        )

    return {
        "export_shareable_workflow_package": export_shareable_workflow_package,
        "import_shareable_workflow_package": import_shareable_workflow_package,
        "get_compatibility_snapshot": get_compatibility_snapshot,
    }
