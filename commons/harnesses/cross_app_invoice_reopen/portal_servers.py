"""Live cross-app HTTP web portals (Odoo-style and ERPNext-style) + synthetic invoice PDF.

Used by tests and CI to verify that one shared declarative operation verifier
(scripts/commons_operation_verifier.py) works across completely different web
ERP DOMs via an independent fresh-session reopen — with zero app-specific
verifier code and zero direct database reads.
"""

from __future__ import annotations

import html
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


def build_synthetic_invoice_pdf(
    *,
    vendor_name: str = "Northwind Lab Supplies Inc.",
    invoice_number: str = "INV-2026-8841",
    invoice_date: str = "2026-12-15",
    currency: str = "USD",
    total_amount: str = "1425.50",
) -> bytes:
    """Create a minimal valid PDF-1.4 supplier invoice with extractable text."""
    lines = [
        "SUPPLIER INVOICE",
        f"Vendor: {vendor_name}",
        f"Invoice Number: {invoice_number}",
        f"Invoice Date: {invoice_date}",
        f"Currency: {currency}",
        f"Total Due: ${total_amount}",
    ]
    stream_ops = ["BT", "/F1 12 Tf", "50 750 Td"]
    for i, line in enumerate(lines):
        esc = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if i > 0:
            stream_ops.append("0 -18 Td")
        stream_ops.append(f"({esc}) Tj")
    stream_ops.append("ET")
    stream = "\n".join(stream_ops).encode("latin-1")

    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("latin-1") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return bytes(out)


class LivePortalHarness:
    """Runs a real local HTTP web portal (either Odoo-style or ERPNext-style DOM)."""

    def __init__(self, flavor: str) -> None:
        if flavor not in ("odoo", "erpnext"):
            raise ValueError(f"Unsupported flavor: {flavor}")
        self.flavor = flavor
        self.records: dict[str, dict[str, Any]] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def start(self) -> str:
        harness = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                if self.headers.get("Content-Type", "").startswith("application/json"):
                    payload = json.loads(raw)
                else:
                    parsed = urllib.parse.parse_qs(raw)
                    payload = {k: v[0] for k, v in parsed.items()}

                rec_id = str(payload.get("record_id") or f"REC-{len(harness.records) + 1}")
                harness.records[rec_id] = dict(payload)
                body = json.dumps({"ok": True, "record_id": rec_id}).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-App-Version", f"{harness.flavor}-harness/1.0")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                prefix = "/web/vendor-bills/" if harness.flavor == "odoo" else "/app/purchase-invoice/"
                if not self.path.startswith(prefix):
                    self.send_response(404)
                    self.end_headers()
                    return
                rec_id = self.path[len(prefix):].split("?", 1)[0]
                rec = harness.records.get(rec_id)
                if not rec:
                    self.send_response(404)
                    self.send_header("X-App-Version", f"{harness.flavor}-harness/1.0")
                    self.end_headers()
                    self.wfile.write(b"<html><body>Not Found</body></html>")
                    return

                err_html = ""
                if rec.get("error_banner"):
                    err_cls = "o_error_banner" if harness.flavor == "odoo" else "msgprint-error"
                    err_html = f'<div class="{err_cls}">{html.escape(str(rec["error_banner"]))}</div>'

                if harness.flavor == "odoo":
                    page = f"""<!doctype html><html><body>
                    {err_html}
                    <h1>Vendor Bill {html.escape(rec_id)}</h1>
                    <span id="o_partner_id">{html.escape(str(rec.get("vendor_name", "")))}</span>
                    <span id="o_ref">{html.escape(str(rec.get("invoice_number", "")))}</span>
                    <span id="o_invoice_date">{html.escape(str(rec.get("invoice_date", "")))}</span>
                    <span id="o_amount_total">{html.escape(str(rec.get("total_amount", "")))}</span>
                    <span id="o_state">{html.escape(str(rec.get("status", "Draft")))}</span>
                    <span id="o_currency">{html.escape(str(rec.get("currency", "USD")))}</span>
                    </body></html>"""
                else:
                    page = f"""<!doctype html><html><body>
                    {err_html}
                    <h1>Purchase Invoice {html.escape(rec_id)}</h1>
                    <div data-field="supplier">{html.escape(str(rec.get("vendor_name", "")))}</div>
                    <div data-field="bill_no">{html.escape(str(rec.get("invoice_number", "")))}</div>
                    <div data-field="bill_date">{html.escape(str(rec.get("invoice_date", "")))}</div>
                    <div data-field="grand_total">{html.escape(str(rec.get("total_amount", "")))}</div>
                    <div data-field="docstatus_label">{html.escape(str(rec.get("status", "Draft")))}</div>
                    <div data-field="currency">{html.escape(str(rec.get("currency", "USD")))}</div>
                    </body></html>"""

                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("X-App-Version", f"{harness.flavor}-harness/1.0")
                self.end_headers()
                self.wfile.write(page.encode("utf-8"))

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
