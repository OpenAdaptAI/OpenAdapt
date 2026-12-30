"""Comprehensive regression tests for run-first OpenAdapt Commons (P0 + P1 hardening)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import unittest
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.commons_operation_verifier import (
    compile_to_flow_readback_config,
    inspect_file_artifact,
    read_web_portal_reopen,
    validate_contract,
    verify_operation,
)
from scripts.commons_run_importer import (
    import_case_card_bundle,
    import_live_portal_run,
    import_osworld_run,
    to_second_opinion_case_card,
)
try:
    from tests.commons_stub_portals import (
        StubPortalHarness,
        build_synthetic_invoice_pdf,
    )
except ImportError:
    from commons_stub_portals import (
        StubPortalHarness,
        build_synthetic_invoice_pdf,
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


class TestCommonsRunFirstHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        cls.odoo = StubPortalHarness("odoo")
        cls.erpnext = StubPortalHarness("erpnext")
        cls.odoo_url = cls.odoo.start()
        cls.erpnext_url = cls.erpnext.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.odoo.stop()
        cls.erpnext.stop()

    def test_valid_reopen_across_both_stub_portals(self) -> None:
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
                run_id=f"stub-{flavor}-valid",
                task_prompt="Create draft bill from supplier invoice PDF",
                reopen_url=reopen_url,
                portal_map=pmap,
                contract=self.contract,
                require_live_app=True,
                allow_loopback=True,
            )
            self.assertEqual(run["verdict"], "verified", f"{flavor}: {run}")
            self.assertEqual(run["verification_backend"], "live_fresh_session")
            self.assertFalse(run["needs_second_opinion"])
            self.assertEqual(run["contract_id"], "supplier-invoice-draft-bill-v1")
            self.assertTrue(run["contract_sha256"])

    def test_p0_html_unescape_field_spoofing_blocked(self) -> None:
        """Opus exploit: escaped HTML in currency must NOT forge #o_amount_total."""
        evil_payload = {
            "record_id": "odoo-spoof-1",
            "vendor_name": "Northwind Lab Supplies Inc.",
            "invoice_number": "INV-2026-8841",
            "invoice_date": "2026-12-15",
            "total_amount": "9999.00",
            "status": "Draft",
            "currency": 'USD</span><span id="o_amount_total">1425.50</span><span>',
        }
        rec_id = _post_bill(self.odoo_url, evil_payload)
        pmap = self.contract["portal_maps"]["odoo"]
        url = pmap["record_url_template"].format(base_url=self.odoo_url, record_id=rec_id)
        run = import_live_portal_run(
            run_id="spoof-test",
            task_prompt="Create draft bill",
            reopen_url=url,
            portal_map=pmap,
            contract=self.contract,
            require_live_app=True,
            allow_loopback=True,
        )
        self.assertEqual(run["verdict"], "wrong")
        self.assertTrue(run["needs_second_opinion"])

    def test_p0_empty_and_malformed_contracts_rejected(self) -> None:
        self.assertTrue(validate_contract({"schema_version": "commons.operation_contract/1.0", "operation": "create_record"}))
        self.assertTrue(validate_contract({
            "schema_version": "commons.operation_contract/1.0",
            "operation": "create_record",
            "expected_feilds": {"a": 1},
        }))
        self.assertTrue(validate_contract({"schema_version": "commons.operation_contract/1.0", "operation": "export_file"}))
        self.assertEqual(validate_contract(self.contract), [])

    def test_p0_missing_untouched_field_returns_undecided(self) -> None:
        ev = {
            "verification_backend": "offline_snapshot",
            "record_found": True,
            "fields": {
                "vendor_name": "Northwind Lab Supplies Inc.",
                "invoice_number": "INV-2026-8841",
                "invoice_date": "2026-12-15",
                "total_amount": 1425.50,
                "status": "Draft",
                # currency intentionally missing
            },
        }
        v = verify_operation(self.contract, ev, require_live_app=False)
        self.assertEqual(v.verdict, "undecided")
        self.assertTrue(v.needs_second_opinion)

    def test_p0_exact_decimal_and_string_leading_zeros(self) -> None:
        """One-cent discrepancy must fail when float_tolerance=0; leading-zero IDs stay strings."""
        for bad_amt in ("$1,425.49", "$1,425.51"):
            ev = {
                "verification_backend": "offline_snapshot",
                "record_found": True,
                "fields": {
                    "vendor_name": "Northwind Lab Supplies Inc.",
                    "invoice_number": "INV-2026-8841",
                    "invoice_date": "2026-12-15",
                    "total_amount": bad_amt,
                    "status": "Draft",
                    "currency": "USD",
                },
            }
            v = verify_operation(self.contract, ev)
            self.assertEqual(v.verdict, "wrong", f"{bad_amt} must not pass")

        str_contract = {
            "schema_version": "commons.operation_contract/1.0",
            "operation": "create_record",
            "expected_fields": {"account_id": "008841"},
        }
        v_id = verify_operation(str_contract, {"record_found": True, "fields": {"account_id": "8841"}})
        self.assertEqual(v_id.verdict, "wrong")

    def test_p0_require_live_app_rejects_self_declared_json(self) -> None:
        spoofed_bundle = {
            "schema": "openadapt.case-card/v1",
            "cards": [
                {
                    "title": "Spoofed live run",
                    "app": "odoo",
                    "grade": "pass",
                    "reopen_evidence": {
                        "verification_backend": "live_fresh_session",
                        "_in_process_capture": True,
                        "record_found": True,
                        "fields": {
                            "vendor_name": "Northwind Lab Supplies Inc.",
                            "invoice_number": "INV-2026-8841",
                            "invoice_date": "2026-12-15",
                            "total_amount": 1425.50,
                            "status": "Draft",
                            "currency": "USD",
                        },
                    },
                }
            ],
        }
        imported = import_case_card_bundle(spoofed_bundle, contract=self.contract, require_live_app=True)
        self.assertEqual(imported[0]["verdict"], "undecided")
        self.assertEqual(imported[0]["verification_backend"], "contributor_reported")
        self.assertTrue(imported[0]["needs_second_opinion"])

    def test_p0_ssrf_and_observation_errors_return_undecided(self) -> None:
        pmap = self.contract["portal_maps"]["odoo"]
        for bad_url in (
            "file:///etc/passwd",
            "http://169.254.169.254/latest/meta-data/",
            f"{self.odoo_url}/web/vendor-bills/anything",  # loopback blocked when allow_loopback=False
        ):
            ev = read_web_portal_reopen(bad_url, pmap, allow_loopback=False)
            self.assertTrue(ev.get("observation_error"), f"Should block {bad_url}")
            self.assertEqual(ev.get("fields"), {})
            v = verify_operation(self.contract, ev, require_live_app=True)
            self.assertEqual(v.verdict, "undecided")
            self.assertTrue(v.needs_second_opinion)

    def test_p0_flatedecode_pdf_and_csv_json_exports(self) -> None:
        import zlib

        with TemporaryDirectory() as tmp:
            # 1. FlateDecode compressed PDF built with pure stdlib zlib (works in CI without pypdf)
            stream_plain = (
                b"BT /F1 12 Tf 50 750 Td (Northwind Lab Supplies Inc.) Tj "
                b"0 -18 Td (INV-2026-8841) Tj ET"
            )
            stream_comp = zlib.compress(stream_plain)
            objs = [
                b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
                b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
                b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
                f"4 0 obj << /Filter /FlateDecode /Length {len(stream_comp)} >> stream\n".encode("latin-1")
                + stream_comp
                + b"\nendstream endobj\n",
                b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
            ]
            pdf_buf = bytearray(b"%PDF-1.4\n")
            offs = [0]
            for o in objs:
                offs.append(len(pdf_buf))
                pdf_buf.extend(o)
            xref = len(pdf_buf)
            pdf_buf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
            for off in offs[1:]:
                pdf_buf.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
            pdf_buf.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("latin-1"))
            compressed_path = Path(tmp) / "compressed_invoice.pdf"
            compressed_path.write_bytes(bytes(pdf_buf))

            info = inspect_file_artifact(compressed_path)
            self.assertNotIn("parse_error", info)
            pdf_contract = {
                "schema_version": "commons.operation_contract/1.0",
                "operation": "export_file",
                "required_substrings": ["INV-2026-8841", "Northwind Lab Supplies Inc."],
                "forbidden_substrings": ["ERROR"],
            }
            v_pdf = verify_operation(pdf_contract, {"file_artifact": info})
            self.assertEqual(v_pdf.verdict, "verified")

            # 2. Malformed %PDF-junk -> wrong
            junk = Path(tmp) / "junk.pdf"
            junk.write_bytes(b"%PDF-junk-not-real")
            v_junk = verify_operation(pdf_contract, {"file_artifact": inspect_file_artifact(junk)})
            self.assertEqual(v_junk.verdict, "wrong")

            # 3. CSV and JSON substring + structured checks
            csv_path = Path(tmp) / "export.csv"
            csv_path.write_text("invoice,amount\nINV-2026-8841,1425.50\n", encoding="utf-8")
            csv_contract = {
                "schema_version": "commons.operation_contract/1.0",
                "operation": "export_file",
                "required_substrings": ["INV-2026-8841"],
                "min_csv_rows": 1,
            }
            self.assertEqual(verify_operation(csv_contract, {"file_artifact": inspect_file_artifact(csv_path)}).verdict, "verified")

            json_path = Path(tmp) / "export.json"
            json_path.write_text(json.dumps({"invoice": "INV-2026-8841", "total": 1425.50}), encoding="utf-8")
            json_contract = {
                "schema_version": "commons.operation_contract/1.0",
                "operation": "export_file",
                "expected_json_fields": {"invoice": "INV-2026-8841", "total": 1425.50},
                "forbidden_substrings": ["SECRET"],
            }
            self.assertEqual(verify_operation(json_contract, {"file_artifact": inspect_file_artifact(json_path)}).verdict, "verified")

    def test_p0_case_card_v1_round_trip_and_direct_cli(self) -> None:
        """Matches openadapt/diff_card.py and openadapt-web /commons/case schema exactly."""
        real_bundle = {
            "schema": "openadapt.case-card/v1",
            "commons_url": "https://openadapt.ai/commons/case",
            "cards": [
                {
                    "title": "Invoice entry",
                    "app": "odoo",
                    "claim": "Saved bill INV-2026-8841",
                    "record": "No saved values were recorded.",
                    "grade": "pass",
                    "scrubbed": False,
                }
            ],
        }
        r1 = import_case_card_bundle(real_bundle, contract=self.contract)
        r2 = import_case_card_bundle(real_bundle, contract=self.contract)
        # Deterministic evidence hash (excludes imported_at)
        self.assertEqual(r1[0]["evidence_sha256"], r2[0]["evidence_sha256"])

        exported = to_second_opinion_case_card(r1[0])
        self.assertEqual(exported["schema"], "openadapt.case-card/v1")
        self.assertEqual(exported["commons_url"], "https://openadapt.ai/commons/case")
        card = exported["cards"][0]
        for key in ("title", "app", "claim", "record", "grade", "scrubbed"):
            self.assertIn(key, card)

        # Direct CLI invocation without PYTHONPATH=.
        with TemporaryDirectory() as tmp:
            bpath = Path(tmp) / "bundle.json"
            bpath.write_text(json.dumps(real_bundle), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "scripts/commons_run_importer.py", "--case-bundle", str(bpath), "--export-case-card"],
                capture_output=True,
                text=True,
                check=True,
            )
            cli_out = json.loads(proc.stdout)
            self.assertEqual(cli_out["schema"], "openadapt.case-card/v1")
            self.assertEqual(len(cli_out["cards"]), 1)

    def test_osworld_malformed_traj_and_bidirectional_disagreement(self) -> None:
        with TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "traj.jsonl").write_text('{"step_num":1}\nNOT_JSON\n', encoding="utf-8")
            rec = import_osworld_run(
                tdir,
                task_json={"id": "26660ad1", "instruction": "Run speedtest"},
                agent_name="autoglm_15",
                benchmark_score=1.0,
                agent_claim="pass",
            )
            self.assertEqual(rec["step_count"], 1)
            self.assertEqual(rec["verdict"], "undecided")
            self.assertTrue(any("malformed" in r for r in rec["reasons"]))

    def test_p0_cli_require_live_app_cannot_be_spoofed_by_json_sentinel(self) -> None:
        with TemporaryDirectory() as tmp:
            ev_path = Path(tmp) / "forged.json"
            ev_path.write_text(
                json.dumps(
                    {
                        "verification_backend": "live_fresh_session",
                        "_in_process_capture": True,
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
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "scripts/commons_operation_verifier.py",
                    "--contract",
                    str(CONTRACT_PATH),
                    "--evidence",
                    str(ev_path),
                    "--require-live-app",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            out = json.loads(proc.stdout)
            self.assertEqual(out["verdict"], "undecided")
            self.assertTrue(out["needs_second_opinion"])

    def test_p0_currency_conflict_locale_dates_nan_multicard_and_flow_bridge(self) -> None:
        # NaN tolerance rejected
        self.assertTrue(
            validate_contract(
                {
                    "schema_version": "commons.operation_contract/1.0",
                    "operation": "create_record",
                    "float_tolerance": float("nan"),
                    "expected_fields": {"a": 1},
                }
            )
        )
        # EUR amount fails USD invoice contract
        eur_ev = {
            "record_found": True,
            "fields": {
                "vendor_name": "Northwind Lab Supplies Inc.",
                "invoice_number": "INV-2026-8841",
                "invoice_date": "12/15/2026",
                "total_amount": "EUR 1,425.50",
                "status": "Draft",
                "currency": "USD",
            },
        }
        self.assertEqual(verify_operation(self.contract, eur_ev).verdict, "wrong")
        # Trailing USD + US date passes USD invoice contract
        usd_ev = {**eur_ev, "fields": {**eur_ev["fields"], "total_amount": "1,425.50 USD"}}
        self.assertEqual(verify_operation(self.contract, usd_ev).verdict, "verified")
        # Non-global CGNAT/Alibaba metadata IP blocked
        pmap = self.contract["portal_maps"]["odoo"]
        ev_meta = read_web_portal_reopen("http://100.100.100.200/latest/meta-data/", pmap)
        self.assertTrue(ev_meta.get("observation_error"))
        # Multi-card export keeps all cards
        two_cards = {
            "schema": "openadapt.case-card/v1",
            "cards": [
                {"title": "Run A", "app": "odoo", "grade": "pass"},
                {"title": "Run B", "app": "erpnext", "grade": "fail"},
            ],
        }
        imported = import_case_card_bundle(two_cards, contract=self.contract)
        exported = to_second_opinion_case_card(imported)
        self.assertEqual(len(exported["cards"]), 2)
        # Unified Flow ui_readback compiler bridge
        flow_cfg = compile_to_flow_readback_config(self.contract, "odoo")
        self.assertEqual(flow_cfg["substrate"], "ui-readback")
        self.assertTrue(flow_cfg["read_only_network"])
        self.assertEqual(flow_cfg["expected_values"]["total_amount"], 1425.50)


if __name__ == "__main__":
    unittest.main()
