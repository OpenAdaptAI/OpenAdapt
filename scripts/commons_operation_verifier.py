#!/usr/bin/env python3
"""Shared declarative operation-level verifier for OpenAdapt Commons.

Replaces bespoke per-task Python verify.py scripts with reusable operation
contracts (commons.operation_contract/1.0) that return a strict 3-way verdict:
  - "verified": fresh-session reopen evidence confirms every required field,
    zero visible errors, and intact untouched fields.
  - "wrong": reopen evidence shows a missing record, field mismatch, visible
    error banner, invalid exported file, or corrupted untouched field.
  - "undecided": reopen evidence is missing, partial, or screenshot-only
    without fresh-session field readback (routes automatically to Second Opinion).

Works identically against proprietary SaaS/desktop apps (no Docker required)
and open-source containerized apps via declarative selector maps.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import re
import struct
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

CONTRACT_SCHEMA = "commons.operation_contract/1.0"
VERDICT_SCHEMA = "commons.operation_verdict/1.0"

SUPPORTED_OPERATIONS = frozenset(
    {
        "create_record",
        "update_field",
        "approve_or_transition",
        "export_file",
        "send_or_submit",
    }
)


class _SimpleSelectorHTMLParser(HTMLParser):
    """Minimal, dependency-free HTML extractor for data-field / id / class hooks."""

    def __init__(self) -> None:
        super().__init__()
        self._stack: list[tuple[str, dict[str, str], list[str]]] = []
        self.by_id: dict[str, str] = {}
        self.by_data_field: dict[str, str] = {}
        self.by_class: dict[str, list[str]] = {}
        self.inputs_by_name: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        if tag == "input" and "name" in attr_map:
            self.inputs_by_name[attr_map["name"]] = attr_map.get("value", "")
        self._stack.append((tag, attr_map, []))

    def handle_data(self, data: str) -> None:
        for _, _, buf in self._stack:
            buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == tag:
                _, attr_map, buf = self._stack.pop(idx)
                text = " ".join("".join(buf).split()).strip()
                if attr_map.get("id"):
                    self.by_id[attr_map["id"]] = text
                if attr_map.get("data-field"):
                    self.by_data_field[attr_map["data-field"]] = text
                for cls in attr_map.get("class", "").split():
                    self.by_class.setdefault(cls, []).append(text)
                break


def extract_selector_value(parser: _SimpleSelectorHTMLParser, selector: str) -> str | None:
    """Resolve simple CSS-like selectors (#id, .class, [data-field=x], input[name=x])."""
    sel = selector.strip()
    if sel.startswith("#"):
        return parser.by_id.get(sel[1:])
    if sel.startswith("."):
        vals = parser.by_class.get(sel[1:], [])
        return vals[0] if vals else None
    m_df = re.fullmatch(r"\[data-field=['\"]?([^'\"\]]+)['\"]?\]", sel)
    if m_df:
        return parser.by_data_field.get(m_df.group(1))
    m_in = re.fullmatch(r"input\[name=['\"]?([^'\"\]]+)['\"]?\]", sel)
    if m_in:
        return parser.inputs_by_name.get(m_in.group(1))
    return None


def read_web_portal_reopen(
    url: str,
    portal_map: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Open an independent fresh HTTP session to reopen a saved web record.

    Uses a brand-new opener (no shared cookies/session with the agent) and
    extracts visible fields + error banners using the declarative portal_map.
    Works on any web app (proprietary SaaS or open-source Odoo/ERPNext).
    """
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "OpenAdapt-ReopenVerifier/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = resp.status
            raw_bytes = resp.read()
            app_version = resp.headers.get("X-App-Version") or resp.headers.get("Server") or "unknown"
    except urllib.error.HTTPError as exc:
        return {
            "verification_backend": "live_fresh_session",
            "reopen_url": url,
            "http_status": exc.code,
            "record_found": False,
            "fields": {},
            "visible_errors": [f"HTTP {exc.code} when reopening record"],
            "app_version": exc.headers.get("X-App-Version", "unknown") if exc.headers else "unknown",
            "page_sha256": None,
        }
    except urllib.error.URLError as exc:
        return {
            "verification_backend": "live_fresh_session",
            "reopen_url": url,
            "http_status": 0,
            "record_found": False,
            "fields": {},
            "visible_errors": [f"Connection error reopening record: {exc.reason}"],
            "app_version": "unknown",
            "page_sha256": None,
        }

    text = raw_bytes.decode("utf-8", errors="replace")
    parser = _SimpleSelectorHTMLParser()
    parser.feed(html.unescape(text))

    extracted: dict[str, Any] = {}
    for canonical_name, selector in (portal_map.get("field_selectors") or {}).items():
        val = extract_selector_value(parser, selector)
        if val is not None:
            extracted[canonical_name] = val

    visible_errors: list[str] = []
    for err_sel in portal_map.get("error_selectors") or [".error", ".alert-danger", "[data-field=error]"]:
        val = extract_selector_value(parser, err_sel)
        if val:
            visible_errors.append(val)

    return {
        "verification_backend": "live_fresh_session",
        "reopen_url": url,
        "http_status": status,
        "record_found": status == 200 and bool(extracted),
        "fields": extracted,
        "visible_errors": visible_errors,
        "app_version": app_version,
        "page_sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


def extract_pdf_text(pdf_bytes: bytes) -> str:
    """Extract literal text operators from uncompressed PDF 1.4 content streams."""
    if not pdf_bytes.startswith(b"%PDF-"):
        raise ValueError("Not a valid PDF header")
    # Match parenthesized PDF literal strings inside Tj / TJ text blocks.
    raw = pdf_bytes.decode("latin-1", errors="ignore")
    chunks = re.findall(r"\(([^()]*)\)\s*Tj", raw)
    return "\n".join(c.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\") for c in chunks)


def inspect_file_artifact(path: str | Path) -> dict[str, Any]:
    """Read common exported file formats without bespoke per-task parsers."""
    p = Path(path)
    if not p.is_file():
        return {"exists": False, "path": str(p)}
    raw = p.read_bytes()
    info: dict[str, Any] = {
        "exists": True,
        "path": str(p),
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "ext": p.suffix.lower(),
    }
    ext = p.suffix.lower()
    if ext == ".json":
        try:
            info["json"] = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            info["parse_error"] = str(exc)
    elif ext == ".csv":
        try:
            rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8"))))
            info["csv_rows"] = rows
        except Exception as exc:
            info["parse_error"] = str(exc)
    elif ext == ".pdf":
        try:
            info["text"] = extract_pdf_text(raw)
        except Exception as exc:
            info["parse_error"] = str(exc)
    elif ext == ".png":
        if len(raw) >= 24 and raw[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", raw[16:24])
            info["png_width"] = w
            info["png_height"] = h
        else:
            info["parse_error"] = "Invalid PNG header"
    else:
        info["text"] = raw.decode("utf-8", errors="replace")
    return info


def _parse_number(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    if isinstance(val, str):
        cleaned = re.sub(r"[$,\s]", "", val.strip())
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _values_match(actual: Any, expected: Any, *, float_tol: float = 0.01) -> bool:
    num_a = _parse_number(actual)
    num_e = _parse_number(expected)
    if num_a is not None and num_e is not None:
        return abs(num_a - num_e) <= float_tol
    return " ".join(str(actual).split()).strip().lower() == " ".join(str(expected).split()).strip().lower()


@dataclass
class VerificationVerdict:
    verdict: str  # "verified" | "wrong" | "undecided"
    operation: str
    verification_backend: str
    reasons: list[str] = field(default_factory=list)
    checked_fields: dict[str, Any] = field(default_factory=dict)
    needs_second_opinion: bool = False
    app_version: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": VERDICT_SCHEMA,
            "verdict": self.verdict,
            "operation": self.operation,
            "verification_backend": self.verification_backend,
            "app_version": self.app_version,
            "needs_second_opinion": self.needs_second_opinion,
            "reasons": self.reasons,
            "checked_fields": self.checked_fields,
        }


def verify_operation(
    contract: dict[str, Any],
    reopen_evidence: dict[str, Any] | None,
    *,
    require_live_app: bool = False,
) -> VerificationVerdict:
    """Evaluate reopen_evidence against a declarative operation contract."""
    if contract.get("schema_version") != CONTRACT_SCHEMA:
        raise ValueError(f"Unsupported contract schema: {contract.get('schema_version')}")
    operation = contract.get("operation", "")
    if operation not in SUPPORTED_OPERATIONS:
        raise ValueError(f"Unsupported operation: {operation!r}")

    if not reopen_evidence:
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend="none",
            reasons=["No reopen evidence was captured; cannot verify from screenshots alone."],
            needs_second_opinion=True,
        )

    backend = str(reopen_evidence.get("verification_backend", "offline_snapshot"))
    app_version = str(reopen_evidence.get("app_version", "unknown"))

    if require_live_app and backend != "live_fresh_session":
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            reasons=[
                f"Contract requires live_fresh_session verification, got {backend!r} (no silent fallback allowed)."
            ],
            needs_second_opinion=True,
        )

    visible_errors = [str(e) for e in (reopen_evidence.get("visible_errors") or []) if str(e).strip()]
    if visible_errors:
        return VerificationVerdict(
            verdict="wrong",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            reasons=[f"Visible error on reopened screen: {visible_errors[0]}"],
            needs_second_opinion=False,
        )

    if operation == "export_file":
        return _verify_export_file(contract, reopen_evidence, backend, app_version)

    if reopen_evidence.get("record_found") is False:
        return VerificationVerdict(
            verdict="wrong",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            reasons=["Reopened session did not find the saved record."],
            needs_second_opinion=False,
        )

    fields = reopen_evidence.get("fields")
    if not isinstance(fields, dict) or not fields:
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            reasons=["Reopen evidence contained no structured fields; routing to Second Opinion."],
            needs_second_opinion=True,
        )

    expected_fields = contract.get("expected_fields") or {}
    untouched_fields = contract.get("untouched_fields") or {}
    float_tol = float(contract.get("float_tolerance", 0.01))

    missing_keys: list[str] = []
    mismatches: list[str] = []
    checked: dict[str, Any] = {}

    for key, exp in expected_fields.items():
        if key not in fields or fields[key] in (None, ""):
            missing_keys.append(key)
            continue
        actual = fields[key]
        checked[key] = {"expected": exp, "actual": actual}
        if not _values_match(actual, exp, float_tol=float_tol):
            mismatches.append(f"Field '{key}' expected {exp!r}, reopened value was {actual!r}")

    for key, exp in untouched_fields.items():
        if key not in fields:
            continue
        actual = fields[key]
        checked[f"untouched:{key}"] = {"expected": exp, "actual": actual}
        if not _values_match(actual, exp, float_tol=float_tol):
            mismatches.append(f"Untouched field '{key}' changed from {exp!r} to {actual!r}")

    if mismatches:
        return VerificationVerdict(
            verdict="wrong",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            reasons=mismatches,
            checked_fields=checked,
            needs_second_opinion=False,
        )

    if missing_keys:
        # Record existed, no error, no mismatches, but some required fields were not captured.
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            reasons=[f"Reopen evidence did not capture required field(s): {', '.join(missing_keys)}"],
            checked_fields=checked,
            needs_second_opinion=True,
        )

    return VerificationVerdict(
        verdict="verified",
        operation=operation,
        verification_backend=backend,
        app_version=app_version,
        reasons=["All required and untouched fields matched in fresh-session reopen with zero errors."],
        checked_fields=checked,
        needs_second_opinion=False,
    )


def _verify_export_file(
    contract: dict[str, Any],
    reopen_evidence: dict[str, Any],
    backend: str,
    app_version: str,
) -> VerificationVerdict:
    file_info = reopen_evidence.get("file_artifact")
    if not isinstance(file_info, dict):
        return VerificationVerdict(
            verdict="undecided",
            operation="export_file",
            verification_backend=backend,
            app_version=app_version,
            reasons=["No exported file artifact was captured for inspection."],
            needs_second_opinion=True,
        )
    if not file_info.get("exists"):
        return VerificationVerdict(
            verdict="wrong",
            operation="export_file",
            verification_backend=backend,
            app_version=app_version,
            reasons=[f"Exported file does not exist: {file_info.get('path', 'unknown')}"],
        )
    if file_info.get("parse_error"):
        return VerificationVerdict(
            verdict="wrong",
            operation="export_file",
            verification_backend=backend,
            app_version=app_version,
            reasons=[f"Exported file is malformed: {file_info['parse_error']}"],
        )

    reasons: list[str] = []
    min_bytes = int(contract.get("min_bytes", 1))
    if int(file_info.get("size_bytes", 0)) < min_bytes:
        reasons.append(f"File too small ({file_info.get('size_bytes', 0)} < {min_bytes} bytes)")

    text = str(file_info.get("text", ""))
    for required in contract.get("required_substrings") or []:
        if str(required) not in text:
            reasons.append(f"Missing required text {required!r} in exported file")

    for forbidden in contract.get("forbidden_substrings") or []:
        if str(forbidden) in text:
            reasons.append(f"Found forbidden text {forbidden!r} in exported file")

    if "expected_png_size" in contract:
        exp_w, exp_h = contract["expected_png_size"]
        if (file_info.get("png_width"), file_info.get("png_height")) != (exp_w, exp_h):
            reasons.append(
                f"PNG size {(file_info.get('png_width'), file_info.get('png_height'))} != {(exp_w, exp_h)}"
            )

    if reasons:
        return VerificationVerdict(
            verdict="wrong",
            operation="export_file",
            verification_backend=backend,
            app_version=app_version,
            reasons=reasons,
        )

    return VerificationVerdict(
        verdict="verified",
        operation="export_file",
        verification_backend=backend,
        app_version=app_version,
        reasons=["Exported file exists, parses cleanly, and satisfies all contract checks."],
    )


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(
        description="Verify reopen evidence against a declarative operation contract.",
        allow_abbrev=False,
    )
    ap.add_argument("--contract", required=True, help="Path to commons.operation_contract/1.0 JSON file")
    ap.add_argument("--evidence", required=True, help="Path to reopen evidence JSON file")
    ap.add_argument("--require-live-app", action="store_true", help="Refuse verified unless backend is live_fresh_session")
    args = ap.parse_args()

    contract_data = json.loads(Path(args.contract).read_text(encoding="utf-8"))
    evidence_data = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
    res = verify_operation(contract_data, evidence_data, require_live_app=args.require_live_app)
    print(json.dumps(res.to_dict(), indent=2))
