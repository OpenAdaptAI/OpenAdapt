"""End-to-end tests for run-first OpenAdapt Commons:
- Zero-code run importer (OSWorld, case-card/v1, live reopen)
- Shared declarative operation-level verifier (verified / wrong / undecided)
- Live cross-app invoice reopen across two distinct web ERP portals (Odoo + ERPNext)
  using zero app-specific verifier code.
"""

from __future__ import annotations

import json
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from commons.harnesses.cross_app_invoice_reopen.portal_servers import (
    LivePortalHarness,
    build_synthetic_invoice_pdf,
)
from scripts.commons_operation_verifier import (
    inspect_file_artifact,
    verify_operation,
)
from scripts.commons_run_importer import (
    import_case_card_bundle,
    import_live_portal_run,
    import_osworld_run,
    to_second_opinion_case_card,
)

CONTRACT_PATH = Path("commons/contracts/supplier_invoice_draft_bill.json")


def _post_bill(base_url: str, payload: dict) -> str:
    req = urllib.request.Request(
        f"{base_url}/api/bills",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))["record_id"]


class TestCrossAppInvoiceReopen(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        cls.odoo = LivePortalHarness("odoo")
        cls.erpnext = LivePortalHarness("erpnext")
        cls.odoo_url = cls.odoo.start()
        cls.erpnext_url = cls.erpnext.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.odoo.stop()
        cls.erpnext.stop()

    def test_synthetic_invoice_pdf_extracts_cleanly(self) -> None:
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "supplier_invoice.pdf"
            pdf_path.write_bytes(build_synthetic_invoice_pdf())
            info = inspect_file_artifact(pdf_path)
            self.assertTrue(info["exists"])
            self.assertNotIn("parse_error", info)
            self.assertIn("Northwind Lab Supplies Inc.", info["text"])
            self.assertIn("INV-2026-8841", info["text"])
            self.assertIn("1425.50", info["text"])

    def test_same_contract_verifies_both_odoo_and_erpnext_on_fresh_reopen(self) -> None:
        valid_payload = {
            "vendor_name": "Northwind Lab Supplies Inc.",
            "invoice_number": "INV-2026-8841",
            "invoice_date": "2026-12-15",
            "total_amount": "$1,425.50",
            "status": "Draft",
            "currency": "USD",
        }
        for flavor, base_url in [("odoo", self.odoo_url), ("erpnext", self.erpnext_url)]:
            rec_id = _post_bill(base_url, {**valid_payload, "record_id": f"{flavor}-valid-1"})
            pmap = self.contract["portal_maps"][flavor]
            reopen_url = pmap["record_url_template"].format(base_url=base_url, record_id=rec_id)
            run = import_live_portal_run(
                run_id=f"live-{flavor}-valid",
                task_prompt="Create draft bill from supplier invoice PDF",
                reopen_url=reopen_url,
                portal_map=pmap,
                contract=self.contract,
                require_live_app=True,
            )
            self.assertEqual(run["verdict"], "verified", f"{flavor}: {run}")
            self.assertEqual(run["verification_backend"], "live_fresh_session")
            self.assertFalse(run["needs_second_opinion"])

    def test_real_failure_modes_rejected_across_both_portals(self) -> None:
        base_valid = {
            "vendor_name": "Northwind Lab Supplies Inc.",
            "invoice_number": "INV-2026-8841",
            "invoice_date": "2026-12-15",
            "total_amount": "1425.50",
            "status": "Draft",
            "currency": "USD",
        }
        bad_variants = [
            ("wrong_amount", {**base_valid, "total_amount": "1000.00"}),
            ("wrong_vendor", {**base_valid, "vendor_name": "Contoso Ltd."}),
            ("error_banner", {**base_valid, "error_banner": "ValidationError: duplicate invoice"}),
            ("corrupted_currency", {**base_valid, "currency": "EUR"}),
        ]
        for flavor, base_url in [("odoo", self.odoo_url), ("erpnext", self.erpnext_url)]:
            pmap = self.contract["portal_maps"][flavor]
            for label, payload in bad_variants:
                rec_id = _post_bill(base_url, {**payload, "record_id": f"{flavor}-{label}"})
                reopen_url = pmap["record_url_template"].format(base_url=base_url, record_id=rec_id)
                run = import_live_portal_run(
                    run_id=f"live-{flavor}-{label}",
                    task_prompt="Create draft bill",
                    reopen_url=reopen_url,
                    portal_map=pmap,
                    contract=self.contract,
                    require_live_app=True,
                )
                self.assertEqual(run["verdict"], "wrong", f"{flavor}/{label}: {run}")
                # Agent claimed pass, reopen found wrong -> routed to Second Opinion
                self.assertTrue(run["needs_second_opinion"])

            # Unsaved draft (404 on fresh reopen)
            missing_url = pmap["record_url_template"].format(base_url=base_url, record_id="never-saved-999")
            run_missing = import_live_portal_run(
                run_id=f"live-{flavor}-unsaved",
                task_prompt="Create draft bill",
                reopen_url=missing_url,
                portal_map=pmap,
                contract=self.contract,
                require_live_app=True,
            )
            self.assertEqual(run_missing["verdict"], "wrong")
            self.assertTrue(run_missing["needs_second_opinion"])

    def test_require_live_app_refuses_silent_offline_fallback(self) -> None:
        offline_ev = {
            "verification_backend": "offline_snapshot",
            "record_found": True,
            "fields": {
                "vendor_name": "Northwind Lab Supplies Inc.",
                "invoice_number": "INV-2026-8841",
                "invoice_date": "2026-12-15",
                "total_amount": 1425.50,
                "status": "Draft",
                "currency": "USD",
            },
        }
        v_live = verify_operation(self.contract, offline_ev, require_live_app=True)
        self.assertEqual(v_live.verdict, "undecided")
        self.assertTrue(v_live.needs_second_opinion)

    def test_zero_code_importers_and_second_opinion_export(self) -> None:
        # 1. Case-card bundle with missing reopen evidence -> undecided + Second Opinion
        bundle = {
            "schema_version": "openadapt.case-card/v1",
            "cases": [{"id": "wrap-run-1", "task": "Update vendor bill", "claimed_outcome": "pass"}],
        }
        imported = import_case_card_bundle(bundle, contract=self.contract)
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0]["verdict"], "undecided")
        self.assertTrue(imported[0]["needs_second_opinion"])

        exported = to_second_opinion_case_card(imported[0])
        self.assertEqual(exported["schema_version"], "openadapt.case-card/v1")
        self.assertEqual(exported["cases"][0]["reopen_verdict"], "undecided")

        # 2. OSWorld trajectory directory import (zero contributor Python)
        with TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "traj.jsonl").write_text('{"step_num":1,"action":"DONE"}\n', encoding="utf-8")
            (tdir / "step_1.png").write_bytes(b"fake")
            rec = import_osworld_run(
                tdir,
                task_json={"id": "26660ad1", "instruction": "Run speedtest and save results"},
                agent_name="autoglm_15",
                benchmark_score=1.0,
            )
            self.assertEqual(rec["verdict"], "undecided")
            self.assertEqual(rec["step_count"], 1)
            self.assertTrue(rec["needs_second_opinion"])


if __name__ == "__main__":
    unittest.main()
