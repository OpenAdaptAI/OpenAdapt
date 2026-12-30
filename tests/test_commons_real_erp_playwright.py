"""Live Playwright fresh-session reopen E2E tests against REAL Odoo 17 and REAL ERPNext v15.

Runs the EXACT SAME declarative commons.operation_contract/1.0 and shared
scripts/commons_operation_verifier.py against both live ERP containers via
independent authenticated Playwright Chromium sessions (zero app-specific
verifier code, zero direct database reads).

Skips automatically when the live ERP containers are not reachable (e.g., standard CI).
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import unittest
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from scripts.commons_operation_verifier import (
    read_playwright_portal_reopen,
    verify_operation,
)

ODOO_URL = os.environ.get("ODOO_BASE_URL", "http://127.0.0.1:19202")
ODOO_DB = os.environ.get("ODOO_DB", "oa_day3")
ODOO_USER = os.environ.get("ODOO_USER", "admin")
ODOO_PASS = os.environ.get("ODOO_PASS", "admin")

ERPNEXT_URL = os.environ.get("ERPNEXT_BASE_URL", "http://127.0.0.1:19201")
ERPNEXT_USER = os.environ.get("ERPNEXT_USER", "Administrator")
ERPNEXT_PASS = os.environ.get("ERPNEXT_PASS", "admin")


def _is_reachable(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=2.0) as resp:
            return resp.status < 500
    except Exception:
        return False


def _odoo_rpc(method: str, model: str, args: list[Any], kwargs: dict[str, Any] | None = None) -> Any:
    payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "id": 1,
        "params": {
            "service": "object",
            "method": "execute_kw",
            "args": [ODOO_DB, 2, ODOO_PASS, model, method, args, kwargs or {}],
        },
    }
    req = urllib.request.Request(
        f"{ODOO_URL}/jsonrpc",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if "error" in data:
            raise RuntimeError(f"Odoo RPC error: {data['error']}")
        return data.get("result")


def _erpnext_opener() -> urllib.request.OpenerDirector:
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.open(
        urllib.request.Request(
            f"{ERPNEXT_URL}/api/method/login",
            data=urllib.parse.urlencode({"usr": ERPNEXT_USER, "pwd": ERPNEXT_PASS}).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ),
        timeout=10.0,
    )
    return op


# Shared declarative contract verified across BOTH real Odoo 17 and real ERPNext v15
SHARED_INVOICE_CONTRACT: dict[str, Any] = {
    "schema_version": "commons.operation_contract/1.0",
    "contract_id": "real-erp-supplier-invoice-draft-v1",
    "operation": "create_record",
    "float_tolerance": 0,
    "expected_fields": {
        "invoice_number": "INV-OA-LIVE-8841",
        "total_amount": 1425.50,
        "status": "Draft",
    },
    "portal_maps": {
        "odoo17": {
            "portal_name": "odoo17",
            "reopen_backend": "playwright",
            "wait_for_selector": ".o_form_view",
            "field_selectors": {
                "invoice_number": 'div[name="ref"] input',
                "total_amount": 'span[name="amount_total"]',
                "status": 'div[name="state"] .o_arrow_button_current',
            },
            "error_selectors": [".o_error_dialog", ".alert-danger"],
        },
        "erpnext15": {
            "portal_name": "erpnext15",
            "reopen_backend": "playwright",
            "wait_for_selector": '[data-fieldname="bill_no"]',
            "field_selectors": {
                "invoice_number": '[data-fieldname="bill_no"] input',
                "total_amount": '[data-fieldname="grand_total"] .control-value',
                "status": ".page-head .indicator-pill",
            },
            "error_selectors": [".msgprint-dialog .msgprint", ".alert-danger"],
        },
    },
}


class TestRealERPCrossAppPlaywrightReopen(unittest.TestCase):
    @unittest.skipUnless(_is_reachable(f"{ODOO_URL}/web/login"), "Live Odoo 17 container not reachable")
    def test_real_odoo17_fresh_playwright_reopen_valid_and_wrong(self) -> None:
        partners = _odoo_rpc("search_read", "res.partner", [[]], {"fields": ["id"], "limit": 1})
        partner_id = partners[0]["id"]
        created_ids: list[int] = []
        auth = {
            "login_url": f"{ODOO_URL}/web/login",
            "username_selector": 'input[name="login"]',
            "password_selector": 'input[name="password"]',
            "submit_selector": 'button[type="submit"]',
            "username": ODOO_USER,
            "password": ODOO_PASS,
            "post_login_selector": ".o_main_navbar",
        }
        pmap = SHARED_INVOICE_CONTRACT["portal_maps"]["odoo17"]
        try:
            # 1. Valid draft vendor bill ($1,425.50)
            valid_id = _odoo_rpc(
                "create",
                "account.move",
                [
                    {
                        "move_type": "in_invoice",
                        "partner_id": partner_id,
                        "ref": "INV-OA-LIVE-8841",
                        "invoice_date": "2026-12-15",
                        "invoice_line_ids": [(0, 0, {"name": "Lab reagents", "quantity": 1.0, "price_unit": 1425.50})],
                    }
                ],
            )
            created_ids.append(valid_id)
            ev_valid = read_playwright_portal_reopen(
                f"{ODOO_URL}/web#id={valid_id}&model=account.move&view_type=form",
                pmap,
                auth=auth,
                allow_loopback=True,
            )
            v_valid = verify_operation(SHARED_INVOICE_CONTRACT, ev_valid, require_live_app=True)
            self.assertEqual(v_valid.verdict, "verified", f"Odoo valid failed: {v_valid.to_dict()} | ev={ev_valid}")
            self.assertEqual(v_valid.verification_backend, "live_fresh_session")

            # 2. Wrong-amount draft vendor bill ($999.00)
            wrong_id = _odoo_rpc(
                "create",
                "account.move",
                [
                    {
                        "move_type": "in_invoice",
                        "partner_id": partner_id,
                        "ref": "INV-OA-LIVE-8841",
                        "invoice_date": "2026-12-15",
                        "invoice_line_ids": [(0, 0, {"name": "Lab reagents", "quantity": 1.0, "price_unit": 999.00})],
                    }
                ],
            )
            created_ids.append(wrong_id)
            ev_wrong = read_playwright_portal_reopen(
                f"{ODOO_URL}/web#id={wrong_id}&model=account.move&view_type=form",
                pmap,
                auth=auth,
                allow_loopback=True,
            )
            v_wrong = verify_operation(SHARED_INVOICE_CONTRACT, ev_wrong, require_live_app=True)
            self.assertEqual(v_wrong.verdict, "wrong", f"Odoo wrong failed: {v_wrong.to_dict()}")
        finally:
            if created_ids:
                _odoo_rpc("unlink", "account.move", [created_ids])

    @unittest.skipUnless(_is_reachable(f"{ERPNEXT_URL}/login"), "Live ERPNext v15 container not reachable")
    def test_real_erpnext15_fresh_playwright_reopen_valid_and_wrong(self) -> None:
        op = _erpnext_opener()
        suppliers = json.loads(op.open(f"{ERPNEXT_URL}/api/resource/Supplier?limit_page_length=1", timeout=10).read())["data"]
        items = json.loads(op.open(f"{ERPNEXT_URL}/api/resource/Item?limit_page_length=1", timeout=10).read())["data"]
        supplier = suppliers[0]["name"]
        item_code = items[0]["name"]
        created_names: list[str] = []
        auth = {
            "login_url": f"{ERPNEXT_URL}/login",
            "username_selector": "#login_email",
            "password_selector": "#login_password",
            "submit_selector": ".btn-login",
            "username": ERPNEXT_USER,
            "password": ERPNEXT_PASS,
            "post_login_url": "**/app**",
        }
        pmap = SHARED_INVOICE_CONTRACT["portal_maps"]["erpnext15"]
        try:
            def _create_pi(rate: float) -> str:
                body = {
                    "supplier": supplier,
                    "bill_no": "INV-OA-LIVE-8841",
                    "bill_date": "2026-12-15",
                    "items": [{"item_code": item_code, "qty": 1, "rate": rate}],
                }
                req = urllib.request.Request(
                    f"{ERPNEXT_URL}/api/resource/Purchase%20Invoice",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                resp = json.loads(op.open(req, timeout=10).read().decode("utf-8"))
                return resp["data"]["name"]

            # 1. Valid draft Purchase Invoice (1425.50)
            valid_name = _create_pi(1425.50)
            created_names.append(valid_name)
            ev_valid = read_playwright_portal_reopen(
                f"{ERPNEXT_URL}/app/purchase-invoice/{valid_name}",
                pmap,
                auth=auth,
                allow_loopback=True,
            )
            v_valid = verify_operation(SHARED_INVOICE_CONTRACT, ev_valid, require_live_app=True)
            self.assertEqual(v_valid.verdict, "verified", f"ERPNext valid failed: {v_valid.to_dict()} | ev={ev_valid}")
            self.assertEqual(v_valid.verification_backend, "live_fresh_session")

            # 2. Wrong-amount draft Purchase Invoice (999.00)
            wrong_name = _create_pi(999.00)
            created_names.append(wrong_name)
            ev_wrong = read_playwright_portal_reopen(
                f"{ERPNEXT_URL}/app/purchase-invoice/{wrong_name}",
                pmap,
                auth=auth,
                allow_loopback=True,
            )
            v_wrong = verify_operation(SHARED_INVOICE_CONTRACT, ev_wrong, require_live_app=True)
            self.assertEqual(v_wrong.verdict, "wrong", f"ERPNext wrong failed: {v_wrong.to_dict()}")
        finally:
            for name in created_names:
                try:
                    op.open(
                        urllib.request.Request(
                            f"{ERPNEXT_URL}/api/resource/Purchase%20Invoice/{urllib.parse.quote(name)}",
                            method="DELETE",
                        ),
                        timeout=10,
                    )
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
