"""Unit + live real-ERP search-to-reopen tests for openadapt_verify.commons_bridge."""

from __future__ import annotations

import http.cookiejar
import json
import os
import unittest
import urllib.parse
import urllib.request
from typing import Any

from openadapt_verify.commons_bridge import (
    compile_to_flow_ui_readback,
    reopen_via_playwright_search,
    validate_commons_contract,
    verify_reopen_observation,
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


UNIFIED_V2_CONTRACT: dict[str, Any] = {
    "schema_version": "commons.operation_contract/2.0",
    "contract_id": "unified-supplier-invoice-v2",
    "operation": "create_record",
    "max_matches": 1,
    "float_tolerance": 0,
    "expected_fields": {
        "vendor_name": "Northwind Lab Supplies Inc.",
        "invoice_number": "INV-OA-V2-8841",
        "invoice_date": "2026-12-15",
        "total_amount": 1425.50,
        "status": "Draft",
    },
    "untouched_fields": {"currency": "USD"},
    "expected_line_items": [
        {"description": "Lab reagents", "qty": 1, "amount": 1425.50},
    ],
    "portal_maps": {
        "odoo17": {
            "search_url": "{base_url}/web#action=362&model=account.move&view_type=list",
            "search_wait_selector": ".o_searchview_input",
            "search_input_selector": ".o_searchview_input",
            "result_row_selector": "tr.o_data_row",
            "wait_for_selector": ".o_form_view",
            "field_selectors": {
                "invoice_number": 'div[name="ref"] input',
                "total_amount": 'span[name="amount_total"]',
                "status": 'div[name="state"] .o_arrow_button_current',
            },
            "error_selectors": [".o_error_dialog", ".alert-danger"],
        },
        "erpnext15": {
            "search_url": "{base_url}/app/purchase-invoice?bill_no={query}",
            "url_filtered": True,
            "search_wait_selector": ".list-row-container, .no-result",
            "result_row_selector": ".list-row-container",
            "result_row_click_selector": "a.ellipsis",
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


class TestCommonsBridgeUnit(unittest.TestCase):
    def test_validate_and_compile_to_flow_ui_readback(self) -> None:
        self.assertEqual(validate_commons_contract(UNIFIED_V2_CONTRACT), [])
        flow_spec = compile_to_flow_ui_readback(UNIFIED_V2_CONTRACT, "odoo17")
        self.assertEqual(flow_spec["substrate"], "ui-readback")
        self.assertTrue(flow_spec["read_only_network"])
        self.assertEqual(flow_spec["max_matches"], 1)
        self.assertEqual(len(flow_spec["expected_line_items"]), 1)

    def test_full_6field_and_line_item_reconciliation(self) -> None:
        good_obs = {
            "match_count": 1,
            "fields": {
                "vendor_name": "Northwind Lab Supplies Inc.",
                "invoice_number": "INV-OA-V2-8841",
                "invoice_date": "12/15/2026",
                "total_amount": "$1,425.50",
                "status": "Draft",
                "currency": "USD",
            },
            "line_items": [{"description": "Lab reagents", "qty": "1", "amount": "$1,425.50"}],
        }
        self.assertEqual(verify_reopen_observation(UNIFIED_V2_CONTRACT, good_obs).verdict, "verified")

        # Duplicate record -> wrong
        dup_obs = {**good_obs, "match_count": 2}
        v_dup = verify_reopen_observation(UNIFIED_V2_CONTRACT, dup_obs)
        self.assertEqual(v_dup.verdict, "wrong")
        self.assertIn("Duplicate", v_dup.reasons[0])

        # Record not found via search -> wrong
        v_zero = verify_reopen_observation(UNIFIED_V2_CONTRACT, {"match_count": 0, "fields": {}})
        self.assertEqual(v_zero.verdict, "wrong")
        self.assertIn("0 matches", v_zero.reasons[0])

        # Wrong line-item amount even if header total matches -> wrong
        bad_line = {**good_obs, "line_items": [{"description": "Lab reagents", "qty": "1", "amount": "$1,000.00"}]}
        self.assertEqual(verify_reopen_observation(UNIFIED_V2_CONTRACT, bad_line).verdict, "wrong")

        # Currency conflict (EUR vs USD) -> wrong
        bad_ccy = {**good_obs, "fields": {**good_obs["fields"], "total_amount": "EUR 1,425.50"}}
        self.assertEqual(verify_reopen_observation(UNIFIED_V2_CONTRACT, bad_ccy).verdict, "wrong")


class TestCommonsBridgeLiveSearchAndDuplicates(unittest.TestCase):
    @unittest.skipUnless(_is_reachable(f"{ODOO_URL}/web/login"), "Live Odoo 17 container not reachable")
    def test_real_odoo17_search_reopen_and_duplicate_detection(self) -> None:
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
        live_contract = {
            **UNIFIED_V2_CONTRACT,
            "expected_fields": {
                "invoice_number": "INV-OA-SRCH-8841",
                "total_amount": 1425.50,
                "status": "Draft",
            },
            "untouched_fields": {},
            "expected_line_items": [],
        }
        try:
            # 1. Single valid bill -> search finds count=1, clicks row, verifies form
            b1 = _odoo_rpc(
                "create",
                "account.move",
                [
                    {
                        "move_type": "in_invoice",
                        "partner_id": partner_id,
                        "ref": "INV-OA-SRCH-8841",
                        "invoice_date": "2026-12-15",
                        "invoice_line_ids": [(0, 0, {"name": "Lab reagents", "quantity": 1.0, "price_unit": 1425.50})],
                    }
                ],
            )
            created_ids.append(b1)
            obs1 = reopen_via_playwright_search(
                live_contract, "odoo17", base_url=ODOO_URL, search_query="INV-OA-SRCH-8841", auth=auth, allow_loopback=True
            )
            v1 = verify_reopen_observation(live_contract, obs1)
            self.assertEqual(v1.verdict, "verified", f"Odoo search-reopen failed: {v1.to_dict()} | obs={obs1}")
            self.assertEqual(v1.match_count, 1)

            # 2. Inject duplicate bill with same ref -> search detects count=2 -> wrong!
            b2 = _odoo_rpc(
                "create",
                "account.move",
                [
                    {
                        "move_type": "in_invoice",
                        "partner_id": partner_id,
                        "ref": "INV-OA-SRCH-8841",
                        "invoice_date": "2026-12-15",
                        "invoice_line_ids": [(0, 0, {"name": "Lab reagents", "quantity": 1.0, "price_unit": 1425.50})],
                    }
                ],
            )
            created_ids.append(b2)
            obs_dup = reopen_via_playwright_search(
                live_contract, "odoo17", base_url=ODOO_URL, search_query="INV-OA-SRCH-8841", auth=auth, allow_loopback=True
            )
            v_dup = verify_reopen_observation(live_contract, obs_dup)
            self.assertEqual(v_dup.verdict, "wrong")
            self.assertEqual(v_dup.match_count, 2)
        finally:
            if created_ids:
                _odoo_rpc("unlink", "account.move", [created_ids])

    @unittest.skipUnless(_is_reachable(f"{ERPNEXT_URL}/login"), "Live ERPNext v15 container not reachable")
    def test_real_erpnext15_search_reopen_missing_and_duplicate_detection(self) -> None:
        op = _erpnext_opener()
        suppliers = json.loads(op.open(f"{ERPNEXT_URL}/api/resource/Supplier?limit_page_length=1", timeout=10).read())["data"]
        items = json.loads(op.open(f"{ERPNEXT_URL}/api/resource/Item?limit_page_length=1", timeout=10).read())["data"]
        supplier, item_code = suppliers[0]["name"], items[0]["name"]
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
        live_contract = {
            **UNIFIED_V2_CONTRACT,
            "expected_fields": {
                "invoice_number": "INV-OA-SRCH-8841",
                "total_amount": 1425.50,
                "status": "Draft",
            },
            "untouched_fields": {},
            "expected_line_items": [],
        }
        try:
            def _create_pi() -> str:
                body = {
                    "supplier": supplier,
                    "bill_no": "INV-OA-SRCH-8841",
                    "bill_date": "2026-12-15",
                    "items": [{"item_code": item_code, "qty": 1, "rate": 1425.50}],
                }
                req = urllib.request.Request(
                    f"{ERPNEXT_URL}/api/resource/Purchase%20Invoice",
                    data=json.dumps(body).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                return json.loads(op.open(req, timeout=10).read().decode("utf-8"))["data"]["name"]

            # 1. Missing/unsaved bill -> count=0 -> wrong
            obs_miss = reopen_via_playwright_search(
                live_contract, "erpnext15", base_url=ERPNEXT_URL, search_query="INV-OA-NEVER-SAVED-9999", auth=auth, allow_loopback=True
            )
            v_miss = verify_reopen_observation(live_contract, obs_miss)
            self.assertEqual(v_miss.verdict, "wrong")
            self.assertEqual(v_miss.match_count, 0)

            # 2. Single valid bill -> search finds count=1, clicks row, verifies form -> verified!
            created_names.append(_create_pi())
            obs1 = reopen_via_playwright_search(
                live_contract, "erpnext15", base_url=ERPNEXT_URL, search_query="INV-OA-SRCH-8841", auth=auth, allow_loopback=True
            )
            v1 = verify_reopen_observation(live_contract, obs1)
            self.assertEqual(v1.verdict, "verified", f"ERPNext search-reopen failed: {v1.to_dict()} | obs={obs1}")
            self.assertEqual(v1.match_count, 1)

            # 3. Duplicate bill -> search finds count=2 -> wrong!
            created_names.append(_create_pi())
            obs_dup = reopen_via_playwright_search(
                live_contract, "erpnext15", base_url=ERPNEXT_URL, search_query="INV-OA-SRCH-8841", auth=auth, allow_loopback=True
            )
            v_dup = verify_reopen_observation(live_contract, obs_dup)
            self.assertEqual(v_dup.verdict, "wrong")
            self.assertEqual(v_dup.match_count, 2)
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
