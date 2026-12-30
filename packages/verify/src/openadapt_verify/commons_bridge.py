"""Unified Commons declarative contract bridge inside openadapt-verify.

Unifies OpenAdapt Commons operation contracts with the installable openadapt-verify
package and openadapt_flow's separate-session UI read-back substrate:
  - Strict typed contract validation (headers, untouched fields, line items, max_matches)
  - Independent search-to-reopen (no pre-known record ID required)
  - Duplicate record detection (match_count > max_matches -> wrong)
  - Line-item + header total reconciliation
  - Compilation to openadapt_flow.runtime.effects.ui_readback config
  - Playwright fresh-context reopen with full context.route() SSRF egress protection
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import re
import socket
import urllib.parse
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

CONTRACT_SCHEMAS = frozenset({"commons.operation_contract/1.0", "commons.operation_contract/2.0"})
VERDICT_SCHEMA = "commons.operation_verdict/2.0"

SUPPORTED_OPERATIONS = frozenset(
    {
        "create_record",
        "update_field",
        "approve_or_transition",
        "export_file",
        "send_or_submit",
    }
)

_CURRENCY_TOKENS = {
    "USD": ("USD", "US$"),
    "EUR": ("EUR", "€"),
    "GBP": ("GBP", "£"),
    "CAD": ("CAD", "CA$"),
    "AUD": ("AUD", "AU$"),
    "JPY": ("JPY", "¥"),
}


def contract_sha256(contract: dict[str, Any]) -> str:
    raw = json.dumps(contract, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def validate_commons_contract(contract: Any) -> list[str]:
    """Validate a Commons operation contract (v1.0 or v2.0 with search/duplicates/line items)."""
    errors: list[str] = []
    if not isinstance(contract, dict):
        return ["Contract must be a JSON object."]
    if contract.get("schema_version") not in CONTRACT_SCHEMAS:
        errors.append(f"Unsupported schema_version: {contract.get('schema_version')!r}")
    op = contract.get("operation")
    if op not in SUPPORTED_OPERATIONS:
        errors.append(f"Unsupported operation: {op!r}")

    if "float_tolerance" in contract:
        tol = contract["float_tolerance"]
        if isinstance(tol, bool) or not isinstance(tol, (int, float)) or math.isnan(tol) or math.isinf(tol) or tol < 0 or tol > 1.0:
            errors.append("float_tolerance must be a finite number between 0 and 1.0")

    if "max_matches" in contract:
        mm = contract["max_matches"]
        if isinstance(mm, bool) or not isinstance(mm, int) or mm < 1:
            errors.append("max_matches must be an integer >= 1")

    if op != "export_file":
        exp = contract.get("expected_fields")
        if not isinstance(exp, dict) or not exp:
            errors.append(f"Operation {op!r} requires non-empty expected_fields")

    if "expected_line_items" in contract:
        lines = contract["expected_line_items"]
        if not isinstance(lines, list) or not all(isinstance(row, dict) and row for row in lines):
            errors.append("expected_line_items must be a list of non-empty dicts")

    return errors


def compile_to_flow_ui_readback(contract: dict[str, Any], portal_name: str) -> dict[str, Any]:
    """Compile a Commons contract into an openadapt_flow ui_readback specification."""
    errs = validate_commons_contract(contract)
    if errs:
        raise ValueError(f"Invalid Commons contract: {'; '.join(errs)}")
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
        "read_only_network": True,
        "max_matches": int(contract.get("max_matches", 1)),
        "search_url": pmap.get("search_url", ""),
        "url_template": pmap.get("record_url_template", ""),
        "wait_for_selector": pmap.get("wait_for_selector", ""),
        "fields": dict(pmap.get("field_selectors") or {}),
        "line_item_row_selector": pmap.get("line_item_row_selector", ""),
        "error_selectors": list(pmap.get("error_selectors") or []),
        "expected_values": {**expected, **untouched},
        "expected_line_items": list(contract.get("expected_line_items") or []),
    }


def _extract_currency(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    for code, tokens in _CURRENCY_TOKENS.items():
        for tok in tokens:
            if tok.isalpha():
                if re.search(rf"\b{re.escape(tok)}\b", val, flags=re.I):
                    return code
            elif tok in val:
                return code
    return None


def _parse_decimal(val: Any) -> Decimal | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, Decimal)):
        d = Decimal(val)
        return None if (d.is_nan() or d.is_infinite()) else d
    if isinstance(val, float):
        return None if (math.isnan(val) or math.isinf(val)) else Decimal(str(val))
    if isinstance(val, str):
        s = val.replace("\u00a0", " ").strip()
        neg = s.startswith("(") and s.endswith(")")
        if neg:
            s = s[1:-1].strip()
        s = re.sub(r"^(?:(?:US|CA|AU)?[$€£¥]|(?:USD|EUR|GBP|CAD|AUD|JPY))\s*", "", s, flags=re.I)
        s = re.sub(r"\s*(?:(?:US|CA|AU)?[$€£¥]|(?:USD|EUR|GBP|CAD|AUD|JPY))$", "", s, flags=re.I)
        s = s.replace(" ", "")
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
            return -d if neg and d > 0 else d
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
    tol: Decimal = Decimal("0"),
    expected_currency: str | None = None,
) -> bool:
    if isinstance(expected, (int, float, Decimal)) and not isinstance(expected, bool):
        ccy = _extract_currency(actual)
        if expected_currency and ccy and ccy != expected_currency.upper():
            return False
        da, de = _parse_decimal(actual), _parse_decimal(expected)
        return da is not None and de is not None and abs(da - de) <= tol
    if isinstance(expected, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", expected.strip()):
        na = _normalize_iso_date(actual)
        if na is not None:
            return na == expected.strip()
    return " ".join(str(actual).split()).strip().lower() == " ".join(str(expected).split()).strip().lower()


def _validate_url(url: str, *, allow_loopback: bool = False) -> tuple[bool, str]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False, f"Blocked non-HTTP(S) scheme: {parsed.scheme!r}"
    if not parsed.hostname:
        return False, "Missing hostname"
    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        return False, f"DNS resolution failed: {exc}"
    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.is_loopback:
            if not allow_loopback:
                return False, f"Loopback {ip} blocked unless allow_loopback=True"
            continue
        if not ip.is_global:
            return False, f"Non-global IP blocked (SSRF): {ip}"
    return True, ""


@dataclass
class UnifiedVerdict:
    verdict: str  # "verified" | "wrong" | "undecided"
    contract_id: str
    contract_sha256: str
    operation: str
    match_count: int | None = None
    reasons: list[str] = field(default_factory=list)
    checked_fields: dict[str, Any] = field(default_factory=dict)
    needs_second_opinion: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": VERDICT_SCHEMA,
            "verdict": self.verdict,
            "contract_id": self.contract_id,
            "contract_sha256": self.contract_sha256,
            "operation": self.operation,
            "match_count": self.match_count,
            "needs_second_opinion": self.needs_second_opinion,
            "reasons": self.reasons,
            "checked_fields": self.checked_fields,
        }


def verify_reopen_observation(contract: dict[str, Any], obs: dict[str, Any] | None) -> UnifiedVerdict:
    """Evaluate a fresh-session reopen observation (search count + headers + line items)."""
    errs = validate_commons_contract(contract)
    if errs:
        raise ValueError(f"Invalid Commons contract: {'; '.join(errs)}")
    cid = str(contract.get("contract_id", ""))
    csha = contract_sha256(contract)
    op = str(contract["operation"])

    if not isinstance(obs, dict) or not obs:
        return UnifiedVerdict("undecided", cid, csha, op, reasons=["No reopen observation provided."], needs_second_opinion=True)

    if obs.get("observation_error"):
        return UnifiedVerdict("undecided", cid, csha, op, reasons=[f"Observation failed: {obs['observation_error']}"], needs_second_opinion=True)

    match_count = obs.get("match_count")
    max_matches = int(contract.get("max_matches", 1))
    if isinstance(match_count, int):
        if match_count == 0:
            return UnifiedVerdict("wrong", cid, csha, op, match_count=0, reasons=["Record not found via independent search (0 matches)."])
        if match_count > max_matches:
            return UnifiedVerdict(
                "wrong",
                cid,
                csha,
                op,
                match_count=match_count,
                reasons=[f"Duplicate record detected: found {match_count} matching records (max allowed: {max_matches})."],
            )

    visible_errors = [str(e) for e in (obs.get("visible_errors") or []) if str(e).strip()]
    if visible_errors:
        return UnifiedVerdict("wrong", cid, csha, op, match_count=match_count, reasons=[f"Visible error on reopened screen: {visible_errors[0]}"])

    fields = obs.get("fields")
    if not isinstance(fields, dict) or not fields:
        return UnifiedVerdict("undecided", cid, csha, op, match_count=match_count, reasons=["No visible fields extracted."], needs_second_opinion=True)

    expected = contract.get("expected_fields") or {}
    untouched = contract.get("untouched_fields") or {}
    tol = Decimal(str(contract.get("float_tolerance", 0)))
    exp_ccy = str(untouched.get("currency") or expected.get("currency") or "").strip().upper() or None

    missing: list[str] = []
    mismatches: list[str] = []
    checked: dict[str, Any] = {}

    for k, exp in expected.items():
        if k not in fields or fields[k] is None or (fields[k] == "" and exp != ""):
            missing.append(k)
            continue
        checked[k] = {"expected": exp, "actual": fields[k]}
        if not _values_match(fields[k], exp, tol=tol, expected_currency=exp_ccy):
            mismatches.append(f"Field '{k}' expected {exp!r}, got {fields[k]!r}")

    for k, exp in untouched.items():
        if k not in fields or fields[k] is None or (fields[k] == "" and exp != ""):
            missing.append(f"untouched:{k}")
            continue
        checked[f"untouched:{k}"] = {"expected": exp, "actual": fields[k]}
        if not _values_match(fields[k], exp, tol=tol, expected_currency=exp_ccy):
            mismatches.append(f"Untouched field '{k}' changed from {exp!r} to {fields[k]!r}")

    # Line-item table + total reconciliation
    expected_lines = contract.get("expected_line_items") or []
    if expected_lines:
        actual_lines = obs.get("line_items")
        if not isinstance(actual_lines, list):
            missing.append("line_items")
        else:
            if len(actual_lines) != len(expected_lines):
                mismatches.append(f"Line-item count expected {len(expected_lines)}, got {len(actual_lines)}")
            else:
                line_sum = Decimal("0")
                for idx, (exp_row, act_row) in enumerate(zip(expected_lines, actual_lines)):
                    for col, exp_val in exp_row.items():
                        act_val = act_row.get(col) if isinstance(act_row, dict) else None
                        if act_val is None or (act_val == "" and exp_val != ""):
                            missing.append(f"line[{idx}].{col}")
                        elif not _values_match(act_val, exp_val, tol=tol, expected_currency=exp_ccy):
                            mismatches.append(f"Line {idx} '{col}' expected {exp_val!r}, got {act_val!r}")
                    if isinstance(act_row, dict) and "amount" in act_row:
                        amt_dec = _parse_decimal(act_row["amount"])
                        if amt_dec is not None:
                            line_sum += amt_dec
                if "total_amount" in expected and not mismatches:
                    exp_total = _parse_decimal(expected["total_amount"])
                    if exp_total is not None and abs(line_sum - exp_total) > tol:
                        mismatches.append(f"Line-item sum ({line_sum}) does not reconcile with total_amount ({exp_total})")

    if mismatches:
        return UnifiedVerdict("wrong", cid, csha, op, match_count=match_count, reasons=mismatches, checked_fields=checked)
    if missing:
        return UnifiedVerdict(
            "undecided",
            cid,
            csha,
            op,
            match_count=match_count,
            reasons=[f"Missing reopened field(s): {', '.join(missing)}"],
            checked_fields=checked,
            needs_second_opinion=True,
        )
    return UnifiedVerdict(
        "verified",
        cid,
        csha,
        op,
        match_count=match_count,
        reasons=["Independent search, uniqueness, headers, and line items all verified."],
        checked_fields=checked,
    )


def reopen_via_playwright_search(
    contract: dict[str, Any],
    portal_name: str,
    *,
    base_url: str,
    search_query: str,
    auth: dict[str, str] | None = None,
    storage_state: str | Path | None = None,
    timeout_ms: int = 20000,
    allow_loopback: bool = False,
) -> dict[str, Any]:
    """Independent fresh-session Playwright search-to-reopen (no pre-known record ID).

    1. Opens fresh Chromium context with context.route() SSRF guard.
    2. Logs in via auth or storage_state.
    3. Navigates to portal search_url, filters by search_query, and counts visible rows.
    4. If match_count == 1, clicks the row to reopen the record and reads visible headers + line items.
    """
    pmap = (contract.get("portal_maps") or {}).get(portal_name)
    if not isinstance(pmap, dict):
        return {"observation_error": f"Unknown portal_name: {portal_name!r}"}

    search_url = pmap["search_url"].format(base_url=base_url.rstrip("/"), query=urllib.parse.quote(search_query))
    ok, err = _validate_url(search_url, allow_loopback=allow_loopback)
    if not ok:
        return {"observation_error": err}

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        return {"observation_error": f"Playwright not installed: {exc}"}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx_kwargs: dict[str, Any] = {}
        if storage_state:
            ctx_kwargs["storage_state"] = str(storage_state)
        context = browser.new_context(**ctx_kwargs)
        blocked: list[str] = []

        def _guard(route: Any) -> None:
            rurl = route.request.url
            if rurl.startswith(("data:", "blob:", "about:")):
                route.continue_()
                return
            rok, rerr = _validate_url(rurl, allow_loopback=allow_loopback)
            if not rok:
                blocked.append(f"{rurl} ({rerr})")
                route.abort("blockedbyclient")
                return
            route.continue_()

        context.route("**/*", _guard)
        page = context.new_page()
        try:
            if auth:
                lok, lerr = _validate_url(auth["login_url"], allow_loopback=allow_loopback)
                if not lok:
                    return {"observation_error": f"Blocked login_url: {lerr}"}
                page.goto(auth["login_url"], wait_until="domcontentloaded", timeout=timeout_ms)
                page.fill(auth["username_selector"], auth["username"], timeout=timeout_ms)
                page.fill(auth["password_selector"], auth["password"], timeout=timeout_ms)
                page.click(auth["submit_selector"], timeout=timeout_ms)
                if auth.get("post_login_url"):
                    page.wait_for_url(auth["post_login_url"], timeout=timeout_ms)
                elif auth.get("post_login_selector"):
                    page.wait_for_selector(auth["post_login_selector"], timeout=timeout_ms)

            page.goto(search_url, wait_until="domcontentloaded", timeout=timeout_ms)
            if pmap.get("search_wait_selector"):
                page.wait_for_selector(pmap["search_wait_selector"], timeout=timeout_ms)
                page.wait_for_timeout(1000)

            if pmap.get("search_input_selector"):
                sinp = page.locator(pmap["search_input_selector"]).first
                sinp.fill(search_query, timeout=timeout_ms)
                sinp.press("Enter")
                page.wait_for_timeout(1200)

            row_sel = pmap["result_row_selector"]
            rows = page.locator(row_sel)
            if pmap.get("url_filtered"):
                matched_rows = [rows.nth(i) for i in range(rows.count()) if rows.nth(i).is_visible()]
            else:
                matched_rows = [
                    rows.nth(i)
                    for i in range(rows.count())
                    if rows.nth(i).is_visible() and search_query.lower() in rows.nth(i).inner_text().lower()
                ]
            match_count = len(matched_rows)
            if match_count != 1:
                return {"match_count": match_count, "fields": {}, "visible_errors": []}

            # Click the single matching row to reopen the record form
            click_sel = pmap.get("result_row_click_selector")
            if click_sel:
                matched_rows[0].locator(click_sel).first.click(timeout=timeout_ms)
            else:
                matched_rows[0].click(timeout=timeout_ms)

            if pmap.get("wait_for_selector"):
                page.wait_for_selector(pmap["wait_for_selector"], timeout=timeout_ms)
                page.wait_for_timeout(1000)

            fields: dict[str, Any] = {}
            for cname, sel in (pmap.get("field_selectors") or {}).items():
                loc = page.locator(sel)
                vis = []
                for idx in range(loc.count()):
                    el = loc.nth(idx)
                    if el.is_visible():
                        tag = el.evaluate("e => e.tagName.toLowerCase()")
                        val = el.input_value() if tag in ("input", "textarea", "select") else el.inner_text()
                        vis.append(" ".join(val.split()).strip())
                if len(vis) == 1:
                    fields[cname] = vis[0]

            line_items: list[dict[str, Any]] | None = None
            if pmap.get("line_item_row_selector") and pmap.get("line_item_columns"):
                line_items = []
                lrows = page.locator(pmap["line_item_row_selector"])
                for i in range(lrows.count()):
                    r = lrows.nth(i)
                    if not r.is_visible():
                        continue
                    row_obj: dict[str, Any] = {}
                    for col, csel in pmap["line_item_columns"].items():
                        cloc = r.locator(csel)
                        if cloc.count() > 0 and cloc.first.is_visible():
                            tag = cloc.first.evaluate("e => e.tagName.toLowerCase()")
                            val = cloc.first.input_value() if tag in ("input", "textarea", "select") else cloc.first.inner_text()
                            row_obj[col] = " ".join(val.split()).strip()
                    if row_obj:
                        line_items.append(row_obj)

            visible_errors: list[str] = []
            for esel in pmap.get("error_selectors") or [".alert-danger"]:
                eloc = page.locator(esel)
                for idx in range(eloc.count()):
                    if eloc.nth(idx).is_visible():
                        txt = " ".join(eloc.nth(idx).inner_text().split()).strip()
                        if txt:
                            visible_errors.append(txt)

            if blocked:
                return {"observation_error": f"SSRF egress blocked: {blocked[0]}"}

            return {
                "match_count": match_count,
                "reopen_url": page.url,
                "fields": fields,
                "line_items": line_items,
                "visible_errors": visible_errors,
            }
        except Exception as exc:
            return {"observation_error": f"Playwright search-reopen failed: {type(exc).__name__}: {exc}"}
        finally:
            context.close()
            browser.close()
