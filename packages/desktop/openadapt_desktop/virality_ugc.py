"""Zero-PHI Virality & UGC Engine for MSPs and IT Admins.

Three enterprise-safe sharing loops built strictly on allowlists (never
"redacted recordings"):
1. White-Labeled MSP Monthly Client Report (HTML + JSON):
   Aggregate execution, approval-stop, call-pause, and hours-saved counters
   with the MSP's brand name and an optional subtle "Verified by OpenAdapt"
   footer. Rejects any PII/secret strings before rendering.
2. Allowlist-Only Shareable Workflow Package (.openadapt-pkg.json):
   Exports strictly structural schema fields (step kinds, generic UI labels,
   declared input names, approval gates, verification checks) and blocks any
   emails, phones, IPv4s, SSNs, Windows user paths, or executable scripts.
3. Anonymous Hardware & VDI Compatibility Snapshot:
   Exports opt-in hardware + VDI + Ollama model pass/stop telemetry for the
   public compatibility matrix with zero hostnames, usernames, or client data.
"""

from __future__ import annotations

import html
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from openadapt_desktop.hardware_probe import detect_host_hardware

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
    elif isinstance(value, Mapping):
        for k, v in value.items():
            hits.extend(scan_for_pii(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            hits.extend(scan_for_pii(item, f"{prefix}[{i}]"))
    return hits


def generate_msp_monthly_report(
    *,
    msp_name: str,
    period_label: str,
    runs_total: int,
    verified_runs: int,
    approval_stops: int,
    call_pauses: int,
    drafts_accepted: int = 0,
    drafts_edited: int = 0,
    hours_saved: float = 0.0,
    show_openadapt_badge: bool = True,
) -> dict[str, Any]:
    """Generate a zero-PHI white-labeled MSP monthly proof report (HTML + JSON)."""
    clean_name = str(msp_name or "").strip()
    clean_period = str(period_label or "").strip()
    if not clean_name or not clean_period:
        return {"ok": False, "error": "msp_name and period_label are required."}

    summary = {
        "schema_version": "openadapt.msp-monthly-report/v1",
        "msp_name": clean_name,
        "period_label": clean_period,
        "generated_at": time.time(),
        "metrics": {
            "runs_total": max(0, int(runs_total)),
            "verified_runs": max(0, int(verified_runs)),
            "approval_stops": max(0, int(approval_stops)),
            "call_pauses": max(0, int(call_pauses)),
            "drafts_accepted": max(0, int(drafts_accepted)),
            "drafts_edited": max(0, int(drafts_edited)),
            "hours_saved": round(max(0.0, float(hours_saved)), 1),
        },
        "zero_phi_attested": True,
    }

    pii_hits = scan_for_pii(summary)
    if pii_hits:
        return {
            "ok": False,
            "error": "Blocked report export: potential PII or secret pattern detected.",
            "pii_hits": pii_hits,
        }

    m = summary["metrics"]
    pass_pct = round((m["verified_runs"] / m["runs_total"]) * 100, 1) if m["runs_total"] else 0.0
    badge_html = (
        '<footer style="margin-top:24px;padding-top:12px;border-top:1px solid #e5e7eb;'
        'font-size:12px;color:#6b7280;">Verified locally by '
        '<a href="https://openadapt.ai/pricing#desktop-pro" style="color:#111827;">'
        "OpenAdapt Desktop</a> — aggregate counters only, zero ticket text or "
        "screenshots included.</footer>"
        if show_openadapt_badge
        else ""
    )

    card_css = "border:1px solid #e5e7eb;border-radius:8px;padding:12px;"
    lbl_css = "font-size:12px;color:#6b7280;"
    val_css = "font-size:24px;font-weight:700;"
    title_esc = html.escape(clean_name)
    period_esc = html.escape(clean_period)
    report_html = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<title>{title_esc} — Automation Proof Report ({period_esc})</title>"
        "</head><body style='font-family:system-ui,-apple-system,sans-serif;"
        "max-width:720px;margin:32px auto;padding:0 16px;color:#111827;'>"
        f"<h1 style='margin:0 0 4px;'>{title_esc}</h1>"
        f"<p style='margin:0 0 20px;color:#4b5563;'>"
        f"Monthly Automation Proof Report · {period_esc}</p>"
        "<div style='display:grid;grid-template-columns:repeat(3,1fr);gap:12px;'>"
        f"<div style='{card_css}'><div style='{lbl_css}'>Verified runs</div>"
        f"<div style='{val_css}'>{m['verified_runs']} / {m['runs_total']} ({pass_pct}%)</div></div>"
        f"<div style='{card_css}'><div style='{lbl_css}'>Human approval stops</div>"
        f"<div style='{val_css}'>{m['approval_stops']}</div></div>"
        f"<div style='{card_css}'><div style='{lbl_css}'>Estimated hours saved</div>"
        f"<div style='{val_css}'>{m['hours_saved']}h</div></div>"
        "</div>"
        "<ul style='margin:20px 0 0;padding-left:20px;line-height:1.6;'>"
        f"<li>Active-call auto-pauses honored: <strong>{m['call_pauses']}</strong></li>"
        f"<li>Ticket drafts accepted unchanged: <strong>{m['drafts_accepted']}</strong> "
        f"(edited before send: <strong>{m['drafts_edited']}</strong>)</li>"
        "<li>Zero client credentials, ticket contents, or screenshots are included "
        "in this report.</li>"
        "</ul>"
        f"{badge_html}"
        "</body></html>"
    )
    return {"ok": True, "summary": summary, "html": report_html}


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
    """IPC handlers for MSP proof reports, shareable workflow packages, and compat snapshots."""

    def export_msp_monthly_report(**params: Any) -> dict[str, Any]:
        return generate_msp_monthly_report(
            msp_name=str(params.get("msp_name") or ""),
            period_label=str(params.get("period_label") or ""),
            runs_total=int(params.get("runs_total") or 0),
            verified_runs=int(params.get("verified_runs") or 0),
            approval_stops=int(params.get("approval_stops") or 0),
            call_pauses=int(params.get("call_pauses") or 0),
            drafts_accepted=int(params.get("drafts_accepted") or 0),
            drafts_edited=int(params.get("drafts_edited") or 0),
            hours_saved=float(params.get("hours_saved") or 0.0),
            show_openadapt_badge=bool(params.get("show_openadapt_badge", True)),
        )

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
        "export_msp_monthly_report": export_msp_monthly_report,
        "export_shareable_workflow_package": export_shareable_workflow_package,
        "import_shareable_workflow_package": import_shareable_workflow_package,
        "get_compatibility_snapshot": get_compatibility_snapshot,
    }
