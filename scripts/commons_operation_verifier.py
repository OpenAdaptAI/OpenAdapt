#!/usr/bin/env python3
"""Shared declarative operation-level verifier for OpenAdapt Commons.

Evaluates fresh-session reopen evidence against declarative operation contracts
(commons.operation_contract/1.0) and emits a strict 3-way verdict:
  - "verified": fresh-session reopen confirms every required and untouched
    field with zero visible errors and unambiguous selector matches.
  - "wrong": confirmed mismatch, record-level error banner, corrupted untouched
    field, invalid exported file, or confirmed missing record (404/410).
  - "undecided": missing/partial evidence, ambiguous DOM selector, network/auth
    failure, login redirect, or untrusted contributor-reported backend under
    require_live_app=True (routes automatically to Second Opinion).
"""

from __future__ import annotations

import csv
import hashlib
import io
import ipaddress
import json
import math
import re
import socket
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

# Allow running directly as `python3 scripts/commons_operation_verifier.py` without PYTHONPATH=.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

CONTRACT_SCHEMA = "commons.operation_contract/1.0"
VERDICT_SCHEMA = "commons.operation_verdict/1.0"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap
MAX_ARTIFACT_BYTES = 10 * 1024 * 1024  # 10 MiB hard cap for local file inspection

# Unforgeable in-process sentinel (impossible to spoof via JSON input)
_IN_PROCESS_LIVE_TOKEN = object()

SUPPORTED_OPERATIONS = frozenset(
    {
        "create_record",
        "update_field",
        "approve_or_transition",
        "export_file",
        "send_or_submit",
    }
)

_ALLOWED_CONTRACT_KEYS = frozenset(
    {
        "schema_version",
        "contract_id",
        "operation",
        "description",
        "float_tolerance",
        "expected_fields",
        "untouched_fields",
        "portal_maps",
        "min_bytes",
        "required_substrings",
        "forbidden_substrings",
        "expected_png_size",
        "expected_json_fields",
        "min_csv_rows",
    }
)

_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_SKIP_TEXT_TAGS = frozenset({"script", "style", "noscript", "template"})

_SELECTOR_PATTERNS = (
    re.compile(r"^#[A-Za-z_][A-Za-z0-9_:-]*$"),
    re.compile(r"^\.[A-Za-z_][A-Za-z0-9_-]*$"),
    re.compile(r"^\[data-field=['\"]?[A-Za-z0-9_.-]+['\"]?\]$"),
    re.compile(r"^\[data-fieldname=['\"]?[A-Za-z0-9_.-]+['\"]?\]$"),
    re.compile(r"^\[data-testid=['\"]?[A-Za-z0-9_.-]+['\"]?\]$"),
    re.compile(r"^\[name=['\"]?[A-Za-z0-9_.-]+['\"]?\]$"),
    re.compile(r"^input\[name=['\"]?[A-Za-z0-9_.-]+['\"]?\]$"),
)


def is_supported_selector(selector: str) -> bool:
    s = selector.strip()
    return any(p.fullmatch(s) for p in _SELECTOR_PATTERNS)


def validate_contract(contract: Any) -> list[str]:
    """Validate a commons.operation_contract/1.0 dict; return list of error strings (empty = valid)."""
    errors: list[str] = []
    if not isinstance(contract, dict):
        return ["Contract must be a JSON object."]

    unknown = sorted(set(contract.keys()) - _ALLOWED_CONTRACT_KEYS)
    if unknown:
        errors.append(f"Unknown contract key(s): {', '.join(unknown)}")

    if contract.get("schema_version") != CONTRACT_SCHEMA:
        errors.append(f"schema_version must be {CONTRACT_SCHEMA!r}, got {contract.get('schema_version')!r}")

    op = contract.get("operation")
    if op not in SUPPORTED_OPERATIONS:
        errors.append(f"Unsupported operation: {op!r}")

    if "float_tolerance" in contract:
        tol = contract["float_tolerance"]
        if (
            isinstance(tol, bool)
            or not isinstance(tol, (int, float))
            or math.isnan(tol)
            or math.isinf(tol)
            or tol < 0
            or tol > 1.0
        ):
            errors.append("float_tolerance must be a finite number between 0 and 1.0")

    if op == "export_file":
        has_rule = any(
            k in contract
            for k in ("min_bytes", "required_substrings", "forbidden_substrings", "expected_png_size", "expected_json_fields", "min_csv_rows")
        )
        if not has_rule:
            errors.append("export_file contract must define at least one check rule")
    elif op in SUPPORTED_OPERATIONS:
        exp = contract.get("expected_fields")
        if not isinstance(exp, dict) or not exp:
            errors.append(f"Operation {op!r} requires a non-empty expected_fields dict")
        if "untouched_fields" in contract and not isinstance(contract["untouched_fields"], dict):
            errors.append("untouched_fields must be a dict")

    if "portal_maps" in contract:
        pmaps = contract["portal_maps"]
        if not isinstance(pmaps, dict):
            errors.append("portal_maps must be a dict")
        else:
            for pname, pmap in pmaps.items():
                if not isinstance(pmap, dict):
                    errors.append(f"portal_maps[{pname!r}] must be a dict")
                    continue
                is_pw = pmap.get("reopen_backend") == "playwright"
                fsels = pmap.get("field_selectors") or {}
                if not isinstance(fsels, dict) or not fsels:
                    errors.append(f"portal_maps[{pname!r}].field_selectors must be a non-empty dict")
                else:
                    for fname, sel in fsels.items():
                        if not isinstance(sel, str) or not sel.strip() or (not is_pw and not is_supported_selector(sel)):
                            errors.append(f"Unsupported field selector for {pname}.{fname}: {sel!r}")
                esels = pmap.get("error_selectors") or []
                if not isinstance(esels, list) or not all(
                    isinstance(s, str) and s.strip() and (is_pw or is_supported_selector(s)) for s in esels
                ):
                    errors.append(f"portal_maps[{pname!r}].error_selectors must be a list of supported selectors")

    return errors


def contract_sha256(contract: dict[str, Any]) -> str:
    raw = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class _SafeHTMLParser(HTMLParser):
    """HTML parser that skips script/style, pops void tags, and collects ALL matches per selector."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[tuple[str, dict[str, str], list[str]]] = []
        self._skip_depth: int = 0
        self._in_select: bool = False
        self._select_selected_texts: list[str] = []
        self._in_selected_option: bool = False
        self.by_id: dict[str, list[str]] = {}
        self.by_data_field: dict[str, list[str]] = {}
        self.by_data_fieldname: dict[str, list[str]] = {}
        self.by_data_testid: dict[str, list[str]] = {}
        self.by_name: dict[str, list[str]] = {}
        self.by_class: dict[str, list[str]] = {}
        self.inputs_by_name: dict[str, list[str]] = {}

    def _record_attrs(self, attr_map: dict[str, str], text: str) -> None:
        if attr_map.get("id"):
            self.by_id.setdefault(attr_map["id"], []).append(text)
        if attr_map.get("data-field"):
            self.by_data_field.setdefault(attr_map["data-field"], []).append(text)
        if attr_map.get("data-fieldname"):
            self.by_data_fieldname.setdefault(attr_map["data-fieldname"], []).append(text)
        if attr_map.get("data-testid"):
            self.by_data_testid.setdefault(attr_map["data-testid"], []).append(text)
        if attr_map.get("name"):
            self.by_name.setdefault(attr_map["name"], []).append(text)
        for cls in attr_map.get("class", "").split():
            self.by_class.setdefault(cls, []).append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        if t in _SKIP_TEXT_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "input":
            val = attr_map.get("value", "")
            if attr_map.get("name"):
                self.inputs_by_name.setdefault(attr_map["name"], []).append(val)
            self._record_attrs(attr_map, val)
            return
        if t in _VOID_TAGS:
            return
        if t == "select":
            self._in_select = True
            self._select_selected_texts = []
        if t == "option" and self._in_select and "selected" in attr_map:
            self._in_selected_option = True
        self._stack.append((t, attr_map, []))

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_select:
            if self._in_selected_option:
                self._select_selected_texts.append(data)
            return
        for _, _, buf in self._stack:
            buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TEXT_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0 or t in _VOID_TAGS:
            return
        if t == "option":
            self._in_selected_option = False
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == t:
                _, attr_map, buf = self._stack.pop(idx)
                if t == "select":
                    text = " ".join("".join(self._select_selected_texts).split()).strip()
                    self._in_select = False
                    self._select_selected_texts = []
                else:
                    text = " ".join("".join(buf).split()).strip()
                self._record_attrs(attr_map, text)
                break


def extract_selector_matches(parser: _SafeHTMLParser, selector: str) -> list[str]:
    """Return ALL text matches for a supported selector."""
    sel = selector.strip()
    if sel.startswith("#"):
        return parser.by_id.get(sel[1:], [])
    if sel.startswith("."):
        return parser.by_class.get(sel[1:], [])
    for prefix, store in (
        ("data-field", parser.by_data_field),
        ("data-fieldname", parser.by_data_fieldname),
        ("data-testid", parser.by_data_testid),
        ("name", parser.by_name),
    ):
        m = re.fullmatch(rf"\[{prefix}=['\"]?([^'\"\]]+)['\"]?\]", sel)
        if m:
            return store.get(m.group(1), [])
    m_in = re.fullmatch(r"input\[name=['\"]?([^'\"\]]+)['\"]?\]", sel)
    if m_in:
        return parser.inputs_by_name.get(m_in.group(1), [])
    return []


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never automatically follow redirects (prevents SSRF redirect & header leaks)."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _validate_target_url(url: str, *, allow_loopback: bool = False) -> tuple[bool, str]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False, f"Blocked non-HTTP(S) URL scheme: {parsed.scheme!r}"
    host = parsed.hostname
    if not host:
        return False, "URL is missing a hostname"
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        return False, f"DNS resolution failed for {host!r}: {exc}"

    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.is_loopback:
            if not allow_loopback:
                return False, f"Loopback address {ip} blocked unless allow_loopback=True"
            continue
        if not ip.is_global:
            return False, f"Non-global IP address blocked (SSRF protection): {ip}"
    return True, ""


def read_web_portal_reopen(
    url: str,
    portal_map: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout_s: float = 10.0,
    allow_loopback: bool = False,
) -> dict[str, Any]:
    """Open an independent fresh HTTP session to reopen a saved web record.

    Enforces http/https only, blocks private/metadata IPs (unless allow_loopback=True),
    refuses automatic redirects (prevents SSRF and credential forwarding), caps response
    size, and never calls html.unescape before parsing.
    """
    ok, err = _validate_target_url(url, allow_loopback=allow_loopback)
    if not ok:
        return {
            "verification_backend": "live_fresh_session",
            "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
            "reopen_url": url,
            "http_status": 0,
            "record_found": None,
            "observation_error": err,
            "fields": {},
            "visible_errors": [],
            "app_version": "unknown",
            "page_sha256": None,
        }

    opener = urllib.request.build_opener(_NoRedirectHandler)
    req_headers = {"User-Agent": "OpenAdapt-ReopenVerifier/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)

    try:
        with opener.open(req, timeout=timeout_s) as resp:
            status = resp.status
            raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                return {
                    "verification_backend": "live_fresh_session",
                    "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
                    "reopen_url": url,
                    "http_status": status,
                    "record_found": None,
                    "observation_error": f"Response exceeded {MAX_RESPONSE_BYTES} byte cap",
                    "fields": {},
                    "visible_errors": [],
                    "app_version": "unknown",
                    "page_sha256": None,
                }
            app_version = resp.headers.get("X-App-Version") or resp.headers.get("Server") or "unknown"
    except urllib.error.HTTPError as exc:
        app_ver = exc.headers.get("X-App-Version", "unknown") if exc.headers else "unknown"
        if exc.code in (404, 410):
            return {
                "verification_backend": "live_fresh_session",
                "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
                "reopen_url": url,
                "http_status": exc.code,
                "record_found": False,
                "fields": {},
                "visible_errors": [],
                "app_version": app_ver,
                "page_sha256": None,
            }
        # 3xx redirect (e.g. /login), 401/403 auth wall, 429, 5xx -> observation uncertainty, NOT agent wrong!
        return {
            "verification_backend": "live_fresh_session",
            "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
            "reopen_url": url,
            "http_status": exc.code,
            "record_found": None,
            "observation_error": f"HTTP {exc.code} (auth wall, redirect, or server error)",
            "fields": {},
            "visible_errors": [],
            "app_version": app_ver,
            "page_sha256": None,
        }
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return {
            "verification_backend": "live_fresh_session",
            "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
            "reopen_url": url,
            "http_status": 0,
            "record_found": None,
            "observation_error": f"Connection/read error reopening record: {exc}",
            "fields": {},
            "visible_errors": [],
            "app_version": "unknown",
            "page_sha256": None,
        }

    text = raw_bytes.decode("utf-8", errors="replace")
    parser = _SafeHTMLParser()
    # IMPORTANT: Never call html.unescape(text) before HTMLParser!
    parser.feed(text)

    extracted: dict[str, Any] = {}
    ambiguous_fields: list[str] = []
    for canonical_name, selector in (portal_map.get("field_selectors") or {}).items():
        matches = extract_selector_matches(parser, selector)
        if len(matches) == 1:
            extracted[canonical_name] = matches[0]
        elif len(matches) > 1:
            ambiguous_fields.append(f"{canonical_name} ({len(matches)} elements matched {selector})")

    visible_errors: list[str] = []
    for err_sel in portal_map.get("error_selectors") or [".error", ".alert-danger", "[data-field=error]"]:
        for val in extract_selector_matches(parser, err_sel):
            if val.strip():
                visible_errors.append(val.strip())

    # HTTP 200 with zero matched fields and zero visible errors could be a login page or empty JS shell -> undecided
    record_found: bool | None = True if extracted else None
    obs_err = None
    if not extracted and not visible_errors:
        obs_err = "HTTP 200 page matched zero portal selectors (possible login page or unrendered JS SPA)"

    return {
        "verification_backend": "live_fresh_session",
        "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
        "reopen_url": url,
        "http_status": status,
        "record_found": record_found,
        "observation_error": obs_err,
        "ambiguous_fields": ambiguous_fields,
        "fields": extracted,
        "visible_errors": visible_errors,
        "app_version": app_version,
        "page_sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


def read_playwright_portal_reopen(
    url: str,
    portal_map: dict[str, Any],
    *,
    storage_state: str | Path | None = None,
    auth: dict[str, str] | None = None,
    timeout_ms: int = 20000,
    allow_loopback: bool = False,
) -> dict[str, Any]:
    """Open a real fresh Chromium browser context via Playwright to reopen a JS-rendered web portal.

    Supports either pre-saved `storage_state` or interactive fresh-session login via `auth`:
      {"login_url": ..., "username_selector": ..., "password_selector": ...,
       "submit_selector": ..., "username": ..., "password": ..., "post_login_selector": ...}
    """
    ok, err = _validate_target_url(url, allow_loopback=allow_loopback)
    if not ok:
        return {
            "verification_backend": "live_fresh_session",
            "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
            "reopen_url": url,
            "record_found": None,
            "observation_error": err,
            "fields": {},
            "visible_errors": [],
            "app_version": "unknown",
            "page_sha256": None,
        }
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        return {
            "verification_backend": "live_fresh_session",
            "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
            "reopen_url": url,
            "record_found": None,
            "observation_error": f"Playwright not installed: {exc}",
            "fields": {},
            "visible_errors": [],
            "app_version": "unknown",
            "page_sha256": None,
        }

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx_kwargs: dict[str, Any] = {}
        if storage_state:
            ctx_kwargs["storage_state"] = str(storage_state)
        context = browser.new_context(**ctx_kwargs)
        blocked_egress: list[str] = []

        def _ssrf_route_guard(route: Any) -> None:
            req_url = route.request.url
            if req_url.startswith(("data:", "blob:", "about:")):
                route.continue_()
                return
            rok, rerr = _validate_target_url(req_url, allow_loopback=allow_loopback)
            if not rok:
                blocked_egress.append(f"{req_url} ({rerr})")
                route.abort("blockedbyclient")
                return
            route.continue_()

        context.route("**/*", _ssrf_route_guard)
        page = context.new_page()
        try:
            if auth:
                login_url = auth["login_url"]
                lok, lerr = _validate_target_url(login_url, allow_loopback=allow_loopback)
                if not lok:
                    return {
                        "verification_backend": "live_fresh_session",
                        "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
                        "reopen_url": url,
                        "record_found": None,
                        "observation_error": f"Blocked login_url: {lerr}",
                        "fields": {},
                        "visible_errors": [],
                        "app_version": "playwright-chromium",
                        "page_sha256": None,
                    }
                page.goto(login_url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.fill(auth["username_selector"], auth["username"], timeout=timeout_ms)
                page.fill(auth["password_selector"], auth["password"], timeout=timeout_ms)
                page.click(auth["submit_selector"], timeout=timeout_ms)
                post_url = auth.get("post_login_url")
                post_sel = auth.get("post_login_selector")
                if post_url:
                    page.wait_for_url(post_url, timeout=timeout_ms)
                elif post_sel:
                    page.wait_for_selector(post_sel, timeout=timeout_ms)
                else:
                    page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)

            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if blocked_egress:
                return {
                    "verification_backend": "live_fresh_session",
                    "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
                    "reopen_url": url,
                    "record_found": None,
                    "observation_error": f"SSRF egress blocked: {blocked_egress[0]}",
                    "fields": {},
                    "visible_errors": [],
                    "app_version": "playwright-chromium",
                    "page_sha256": None,
                }
            wait_sel = portal_map.get("wait_for_selector")
            if wait_sel:
                page.wait_for_selector(wait_sel, timeout=timeout_ms)
                page.wait_for_timeout(800)
            # Playwright returns resp=None on same-document hash-fragment SPA navigations (e.g. Odoo /web#id=...)
            status = resp.status if resp is not None else 200
            if status in (404, 410):
                return {
                    "verification_backend": "live_fresh_session",
                    "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
                    "reopen_url": url,
                    "http_status": status,
                    "record_found": False,
                    "fields": {},
                    "visible_errors": [],
                    "app_version": "playwright-chromium",
                    "page_sha256": None,
                }
            if status >= 400 or status == 0:
                return {
                    "verification_backend": "live_fresh_session",
                    "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
                    "reopen_url": url,
                    "http_status": status,
                    "record_found": None,
                    "observation_error": f"Browser received HTTP {status}",
                    "fields": {},
                    "visible_errors": [],
                    "app_version": "playwright-chromium",
                    "page_sha256": None,
                }

            extracted: dict[str, Any] = {}
            ambiguous_fields: list[str] = []
            for canonical_name, selector in (portal_map.get("field_selectors") or {}).items():
                loc = page.locator(selector)
                count = loc.count()
                vis_vals: list[str] = []
                for idx in range(count):
                    item = loc.nth(idx)
                    if item.is_visible():
                        tag = item.evaluate("el => el.tagName.toLowerCase()")
                        val = item.input_value() if tag in ("input", "textarea", "select") else item.inner_text()
                        vis_vals.append(" ".join(val.split()).strip())
                if len(vis_vals) == 1:
                    extracted[canonical_name] = vis_vals[0]
                elif len(vis_vals) > 1:
                    ambiguous_fields.append(f"{canonical_name} ({len(vis_vals)} visible elements matched {selector})")

            visible_errors: list[str] = []
            for err_sel in portal_map.get("error_selectors") or [".error", ".alert-danger"]:
                loc = page.locator(err_sel)
                for idx in range(loc.count()):
                    item = loc.nth(idx)
                    if item.is_visible():
                        txt = " ".join(item.inner_text().split()).strip()
                        if txt:
                            visible_errors.append(txt)

            if blocked_egress:
                return {
                    "verification_backend": "live_fresh_session",
                    "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
                    "reopen_url": page.url,
                    "http_status": status,
                    "record_found": None,
                    "observation_error": f"SSRF subresource blocked: {blocked_egress[0]}",
                    "fields": {},
                    "visible_errors": [],
                    "app_version": "playwright-chromium",
                    "page_sha256": None,
                }

            html_bytes = page.content().encode("utf-8", errors="replace")
            return {
                "verification_backend": "live_fresh_session",
                "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
                "reopen_url": page.url,
                "http_status": status,
                "record_found": True if extracted else None,
                "observation_error": None if (extracted or visible_errors) else "Rendered page matched zero visible selectors",
                "ambiguous_fields": ambiguous_fields,
                "fields": extracted,
                "visible_errors": visible_errors,
                "app_version": "playwright-chromium",
                "page_sha256": hashlib.sha256(html_bytes).hexdigest(),
            }
        except Exception as exc:
            return {
                "verification_backend": "live_fresh_session",
                "_in_process_capture": _IN_PROCESS_LIVE_TOKEN,
                "reopen_url": url,
                "record_found": None,
                "observation_error": f"Playwright reopen failed: {type(exc).__name__}: {exc}",
                "fields": {},
                "visible_errors": [],
                "app_version": "playwright-chromium",
                "page_sha256": None,
            }
        finally:
            context.close()
            browser.close()


def extract_pdf_text(pdf_bytes: bytes) -> str:
    """Extract text from real PDFs (including FlateDecode compressed streams).

    Uses pypdf when available and falls back to pure-stdlib zlib FlateDecode
    decompression so compressed PDFs work in zero-dependency CI environments.
    """
    if not pdf_bytes.startswith(b"%PDF-"):
        raise ValueError("Not a valid PDF header")
    if b"%%EOF" not in pdf_bytes:
        raise ValueError("Malformed PDF: missing %%EOF marker")
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(pdf_bytes), strict=True)
        if not reader.pages:
            raise ValueError("PDF contains zero pages")
        parts = [(page.extract_text() or "") for page in reader.pages]
        return "\n".join(parts).strip()
    except ImportError:
        pass

    # Pure-stdlib PDF stream extractor (supports both uncompressed and FlateDecode streams)
    texts: list[str] = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, flags=re.S):
        stream_data = m.group(1)
        try:
            decoded = zlib.decompress(stream_data)
        except zlib.error:
            decoded = stream_data
        raw = decoded.decode("latin-1", errors="ignore")
        for chunk in re.findall(r"\(([^()]*)\)\s*Tj", raw):
            texts.append(chunk.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\"))
    return "\n".join(texts).strip()


def inspect_file_artifact(path: str | Path) -> dict[str, Any]:
    """Read common exported file formats cleanly (with size cap and raw text for JSON/CSV)."""
    p = Path(path)
    if not p.is_file():
        return {"exists": False, "path": str(p)}
    size = p.stat().st_size
    if size > MAX_ARTIFACT_BYTES:
        return {"exists": True, "path": str(p), "size_bytes": size, "parse_error": f"File exceeds {MAX_ARTIFACT_BYTES} byte cap"}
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
        text = raw.decode("utf-8", errors="replace")
        info["text"] = text
        try:
            info["json"] = json.loads(text)
        except Exception as exc:
            info["parse_error"] = str(exc)
    elif ext == ".csv":
        text = raw.decode("utf-8", errors="replace")
        info["text"] = text
        try:
            rows = list(csv.DictReader(io.StringIO(text)))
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


_CURRENCY_TOKENS = {
    "USD": ("USD", "US$"),
    "EUR": ("EUR", "€"),
    "GBP": ("GBP", "£"),
    "CAD": ("CAD", "CA$"),
    "AUD": ("AUD", "AU$"),
    "JPY": ("JPY", "¥"),
}


def _extract_currency_code(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    for code, tokens in _CURRENCY_TOKENS.items():
        for tok in tokens:
            if tok.isalpha():
                if re.search(rf"\b{re.escape(tok)}\b", s, flags=re.I):
                    return code
            elif tok in s:
                return code
    return None


def _parse_decimal(val: Any) -> Decimal | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, Decimal)):
        d = Decimal(val)
        return None if (d.is_nan() or d.is_infinite()) else d
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        return Decimal(str(val))
    if isinstance(val, str):
        s = val.replace("\u00a0", " ").strip()
        negative = False
        if s.startswith("(") and s.endswith(")"):
            negative = True
            s = s[1:-1].strip()
        # Strip leading or trailing currency codes/symbols (CA$, US$, $, €, £, ¥, USD, EUR, ...)
        s = re.sub(r"^(?:(?:US|CA|AU)?[$€£¥]|(?:USD|EUR|GBP|CAD|AUD|JPY))\s*", "", s, flags=re.I)
        s = re.sub(r"\s*(?:(?:US|CA|AU)?[$€£¥]|(?:USD|EUR|GBP|CAD|AUD|JPY))$", "", s, flags=re.I)
        s = s.replace(" ", "")
        # Handle European decimal format (e.g., 1.425,50 -> 1425.50) vs US format (1,425.50)
        if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+,\d+", s):
            s = s.replace(".", "").replace(",", ".")
        elif re.fullmatch(r"-?\d+,\d{1,2}", s) and "." not in s:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
        try:
            d = Decimal(s)
            if d.is_nan() or d.is_infinite():
                return None
            return -d if negative and d > 0 else d
        except InvalidOperation:
            return None
    return None


def _normalize_iso_date(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", s)
    if m:
        mm, dd, yyyy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mm <= 12 and 1 <= dd <= 31:
            return f"{yyyy:04d}-{mm:02d}-{dd:02d}"
    return None


def _values_match(
    actual: Any,
    expected: Any,
    *,
    float_tol: Decimal = Decimal("0"),
    expected_currency: str | None = None,
) -> bool:
    if isinstance(expected, (int, float, Decimal)) and not isinstance(expected, bool):
        actual_ccy = _extract_currency_code(actual)
        if expected_currency and actual_ccy and actual_ccy != expected_currency.upper():
            return False
        dec_a = _parse_decimal(actual)
        dec_e = _parse_decimal(expected)
        if dec_a is None or dec_e is None:
            return False
        return abs(dec_a - dec_e) <= float_tol
    if isinstance(expected, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", expected.strip()):
        norm_a = _normalize_iso_date(actual)
        if norm_a is not None:
            return norm_a == expected.strip()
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
    contract_id: str = ""
    contract_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": VERDICT_SCHEMA,
            "verdict": self.verdict,
            "operation": self.operation,
            "contract_id": self.contract_id,
            "contract_sha256": self.contract_sha256,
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
    """Evaluate reopen_evidence against a validated declarative operation contract."""
    contract_errors = validate_contract(contract)
    if contract_errors:
        raise ValueError(f"Invalid operation contract: {'; '.join(contract_errors)}")

    operation = str(contract["operation"])
    cid = str(contract.get("contract_id", ""))
    csha = contract_sha256(contract)

    if not isinstance(reopen_evidence, dict) or not reopen_evidence:
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend="none",
            contract_id=cid,
            contract_sha256=csha,
            reasons=["No reopen evidence was captured; cannot verify from screenshots alone."],
            needs_second_opinion=True,
        )

    backend = str(reopen_evidence.get("verification_backend", "contributor_reported"))
    in_process_live = (
        reopen_evidence.get("_in_process_capture") is _IN_PROCESS_LIVE_TOKEN
        and backend == "live_fresh_session"
    )
    app_version = str(reopen_evidence.get("app_version", "unknown"))

    if require_live_app and not in_process_live:
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend=backend if backend != "live_fresh_session" else "contributor_reported",
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=[
                "Contract requires an in-process live_fresh_session capture; refusing self-declared or offline evidence."
            ],
            needs_second_opinion=True,
        )

    if reopen_evidence.get("observation_error"):
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=[f"Observation failed (not blaming agent): {reopen_evidence['observation_error']}"],
            needs_second_opinion=True,
        )

    ambiguous = reopen_evidence.get("ambiguous_fields") or []
    if ambiguous:
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=[f"Ambiguous selector matched multiple elements: {', '.join(ambiguous)}"],
            needs_second_opinion=True,
        )

    visible_errors = [str(e) for e in (reopen_evidence.get("visible_errors") or []) if str(e).strip()]
    if visible_errors:
        return VerificationVerdict(
            verdict="wrong",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=[f"Visible error on reopened screen: {visible_errors[0]}"],
            needs_second_opinion=False,
        )

    if operation == "export_file":
        return _verify_export_file(contract, reopen_evidence, backend, app_version, cid, csha)

    if reopen_evidence.get("record_found") is False:
        return VerificationVerdict(
            verdict="wrong",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=["Reopened session confirmed the saved record does not exist (404/410)."],
            needs_second_opinion=False,
        )

    fields = reopen_evidence.get("fields")
    if not isinstance(fields, dict) or not fields:
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=["Reopen evidence contained no structured fields; routing to Second Opinion."],
            needs_second_opinion=True,
        )

    expected_fields = contract.get("expected_fields") or {}
    untouched_fields = contract.get("untouched_fields") or {}
    float_tol = Decimal(str(contract.get("float_tolerance", 0)))
    expected_ccy = str(untouched_fields.get("currency") or expected_fields.get("currency") or "").strip().upper() or None

    missing_keys: list[str] = []
    mismatches: list[str] = []
    checked: dict[str, Any] = {}

    for key, exp in expected_fields.items():
        if key not in fields or fields[key] is None or (fields[key] == "" and exp != ""):
            missing_keys.append(key)
            continue
        actual = fields[key]
        checked[key] = {"expected": exp, "actual": actual}
        if not _values_match(actual, exp, float_tol=float_tol, expected_currency=expected_ccy):
            mismatches.append(f"Field '{key}' expected {exp!r}, reopened value was {actual!r}")

    for key, exp in untouched_fields.items():
        if key not in fields or fields[key] is None or (fields[key] == "" and exp != ""):
            missing_keys.append(f"untouched:{key}")
            continue
        actual = fields[key]
        checked[f"untouched:{key}"] = {"expected": exp, "actual": actual}
        if not _values_match(actual, exp, float_tol=float_tol, expected_currency=expected_ccy):
            mismatches.append(f"Untouched field '{key}' changed from {exp!r} to {actual!r}")

    if mismatches:
        return VerificationVerdict(
            verdict="wrong",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=mismatches,
            checked_fields=checked,
            needs_second_opinion=False,
        )

    if missing_keys:
        return VerificationVerdict(
            verdict="undecided",
            operation=operation,
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=[f"Reopen evidence did not capture required/untouched field(s): {', '.join(missing_keys)}"],
            checked_fields=checked,
            needs_second_opinion=True,
        )

    return VerificationVerdict(
        verdict="verified",
        operation=operation,
        verification_backend=backend,
        app_version=app_version,
        contract_id=cid,
        contract_sha256=csha,
        reasons=["All required and untouched fields matched in fresh-session reopen with zero errors."],
        checked_fields=checked,
        needs_second_opinion=False,
    )


def _verify_export_file(
    contract: dict[str, Any],
    reopen_evidence: dict[str, Any],
    backend: str,
    app_version: str,
    cid: str,
    csha: str,
) -> VerificationVerdict:
    file_info = reopen_evidence.get("file_artifact")
    if not isinstance(file_info, dict):
        return VerificationVerdict(
            verdict="undecided",
            operation="export_file",
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=["No exported file artifact was captured for inspection."],
            needs_second_opinion=True,
        )
    if not file_info.get("exists"):
        return VerificationVerdict(
            verdict="wrong",
            operation="export_file",
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=[f"Exported file does not exist: {file_info.get('path', 'unknown')}"],
        )
    if file_info.get("parse_error"):
        return VerificationVerdict(
            verdict="wrong",
            operation="export_file",
            verification_backend=backend,
            app_version=app_version,
            contract_id=cid,
            contract_sha256=csha,
            reasons=[f"Exported file is malformed: {file_info['parse_error']}"],
        )

    reasons: list[str] = []
    min_bytes = int(contract.get("min_bytes", 1))
    if int(file_info.get("size_bytes", 0)) < min_bytes:
        reasons.append(f"File too small ({file_info.get('size_bytes', 0)} < {min_bytes} bytes)")

    req_subs = contract.get("required_substrings") or []
    forb_subs = contract.get("forbidden_substrings") or []
    if req_subs or forb_subs:
        text = file_info.get("text")
        if text is None or (file_info.get("ext") == ".pdf" and not str(text).strip()):
            return VerificationVerdict(
                verdict="undecided",
                operation="export_file",
                verification_backend=backend,
                app_version=app_version,
                contract_id=cid,
                contract_sha256=csha,
                reasons=["Could not extract readable text from exported file for substring checks."],
                needs_second_opinion=True,
            )
        text_str = str(text)
        for required in req_subs:
            if str(required) not in text_str:
                reasons.append(f"Missing required text {required!r} in exported file")
        for forbidden in forb_subs:
            if str(forbidden) in text_str:
                reasons.append(f"Found forbidden text {forbidden!r} in exported file")

    if "expected_json_fields" in contract:
        parsed_json = file_info.get("json")
        float_tol = Decimal(str(contract.get("float_tolerance", 0)))
        if not isinstance(parsed_json, dict):
            reasons.append("Expected JSON object in exported file")
        else:
            for k, exp in contract["expected_json_fields"].items():
                if k not in parsed_json or not _values_match(parsed_json[k], exp, float_tol=float_tol):
                    reasons.append(f"JSON field {k!r} expected {exp!r}, got {parsed_json.get(k)!r}")

    if "min_csv_rows" in contract:
        rows = file_info.get("csv_rows")
        if not isinstance(rows, list) or len(rows) < int(contract["min_csv_rows"]):
            reasons.append(f"CSV row count {len(rows) if isinstance(rows, list) else 0} < {contract['min_csv_rows']}")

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
            contract_id=cid,
            contract_sha256=csha,
            reasons=reasons,
        )

    return VerificationVerdict(
        verdict="verified",
        operation="export_file",
        verification_backend=backend,
        app_version=app_version,
        contract_id=cid,
        contract_sha256=csha,
        reasons=["Exported file exists, parses cleanly, and satisfies all contract checks."],
    )


def compile_to_flow_readback_config(contract: dict[str, Any], portal_name: str) -> dict[str, Any]:
    """Compile a Commons operation contract into an openadapt_flow ui_readback config spec.

    Bridges Commons declarative contracts onto the unified Flow/Verify separate-session
    UI read-back engine (openadapt_flow.runtime.effects.ui_readback).
    """
    errs = validate_contract(contract)
    if errs:
        raise ValueError(f"Invalid operation contract: {'; '.join(errs)}")
    pmap = (contract.get("portal_maps") or {}).get(portal_name)
    if not isinstance(pmap, dict):
        raise KeyError(f"Portal {portal_name!r} not found in contract.portal_maps")
    expected = dict(contract.get("expected_fields") or {})
    untouched = dict(contract.get("untouched_fields") or {})
    return {
        "substrate": "ui-readback",
        "contract_id": contract.get("contract_id", ""),
        "contract_sha256": contract_sha256(contract),
        "operation": contract["operation"],
        "portal_name": portal_name,
        "url_template": pmap.get("record_url_template", ""),
        "wait_for_selector": pmap.get("wait_for_selector", ""),
        "read_only_network": True,
        "fields": dict(pmap.get("field_selectors") or {}),
        "error_selectors": list(pmap.get("error_selectors") or []),
        "expected_values": {**expected, **untouched},
    }


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(
        description="Verify reopen evidence against a declarative operation contract.",
        allow_abbrev=False,
    )
    ap.add_argument("--contract", required=True, help="Path to commons.operation_contract/1.0 JSON file")
    ap.add_argument("--evidence", required=True, help="Path to reopen evidence JSON file")
    ap.add_argument("--require-live-app", action="store_true", help="Refuse verified unless captured in-process live")
    args = ap.parse_args()

    contract_data = json.loads(Path(args.contract).read_text(encoding="utf-8"))
    evidence_data = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
    if isinstance(evidence_data, dict):
        evidence_data.pop("_in_process_capture", None)
    res = verify_operation(contract_data, evidence_data, require_live_app=args.require_live_app)
    print(json.dumps(res.to_dict(), indent=2))
