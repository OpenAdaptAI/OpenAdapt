"""Track 1A fixture: synthetic Odoo Community vendor invoice entry and reopen check (#3006).

Persists vendor bill headers and line items in a local SQLite database inside a
TemporaryDirectory, keeping unsaved UI draft entries in a separate JSON buffer so
forgetting to save loses the entry when the bill view is closed and reopened.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .verify import compute_line_amounts

VENDOR_NAME = "Northwind Supplies Example Co."
VENDOR_EMAIL = "billing@example.com"
OTHER_BILL_REF = "BILL/2026/0100"

SCHEMA_SQL = """
CREATE TABLE vendor_bills (
    invoice_ref TEXT PRIMARY KEY,
    vendor_name TEXT NOT NULL,
    vendor_email TEXT NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    subtotal_cents INTEGER NOT NULL,
    tax_total_cents INTEGER NOT NULL,
    grand_total_cents INTEGER NOT NULL
);

CREATE TABLE vendor_bill_lines (
    line_no INTEGER PRIMARY KEY,
    invoice_ref TEXT NOT NULL,
    description TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price_cents INTEGER NOT NULL,
    tax_bps INTEGER NOT NULL,
    line_subtotal_cents INTEGER NOT NULL,
    line_tax_cents INTEGER NOT NULL,
    FOREIGN KEY (invoice_ref) REFERENCES vendor_bills(invoice_ref)
);
"""


def _seed_initial_data(seed: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Generate deterministic per-seed invoice ref and 2 starting line items."""
    invoice_ref = f"BILL/2026/{10 + seed:04d}"
    mat_price = 4500 + (seed % 5) * 250
    label_price = 1800 + (seed % 4) * 150

    raw_lines = [
        (1, "Office Ergonomic Mats", 3, mat_price, 1000),
        (2, "Bulk Thermal Labels", 6, label_price, 1000),
    ]
    lines: list[dict[str, Any]] = []
    sub_total = 0
    tax_total = 0
    for line_no, desc, qty, unit_cents, tax_bps in raw_lines:
        l_sub, l_tax = compute_line_amounts(qty, unit_cents, tax_bps)
        sub_total += l_sub
        tax_total += l_tax
        lines.append(
            {
                "line_no": line_no,
                "description": desc,
                "quantity": qty,
                "unit_price_cents": unit_cents,
                "tax_bps": tax_bps,
                "line_subtotal_cents": l_sub,
                "line_tax_cents": l_tax,
            }
        )

    bill = {
        "invoice_ref": invoice_ref,
        "vendor_name": VENDOR_NAME,
        "vendor_email": VENDOR_EMAIL,
        "currency": "USD",
        "status": "draft",
        "subtotal_cents": sub_total,
        "tax_total_cents": tax_total,
        "grand_total_cents": sub_total + tax_total,
    }
    return bill, lines


class OdooVendorInvoiceWorkspace:
    """Sandboxed SQLite + UI draft workspace simulating an Odoo vendor bill view."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict[str, Any], dict[str, Any]]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_odoo_bill_")
        self.root = Path(self.sandbox.name)
        self.db_path = self.root / "odoo_accounting.sqlite3"
        self.ui_session_path = self.root / "ui_session.json"
        self.ui_draft_path = self.root / "ui_draft.json"
        self.seed = seed

        bill, lines = _seed_initial_data(seed)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute(
                """
                INSERT INTO vendor_bills (
                    invoice_ref, vendor_name, vendor_email, currency, status,
                    subtotal_cents, tax_total_cents, grand_total_cents
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bill["invoice_ref"],
                    bill["vendor_name"],
                    bill["vendor_email"],
                    bill["currency"],
                    bill["status"],
                    bill["subtotal_cents"],
                    bill["tax_total_cents"],
                    bill["grand_total_cents"],
                ),
            )
            for line in lines:
                conn.execute(
                    """
                    INSERT INTO vendor_bill_lines (
                        line_no, invoice_ref, description, quantity,
                        unit_price_cents, tax_bps, line_subtotal_cents, line_tax_cents
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        line["line_no"],
                        bill["invoice_ref"],
                        line["description"],
                        line["quantity"],
                        line["unit_price_cents"],
                        line["tax_bps"],
                        line["line_subtotal_cents"],
                        line["line_tax_cents"],
                    ),
                )
            conn.commit()

        self._write_ui(form_open=True, validation_banner="", draft_lines=[])
        return (
            {
                "db_path": str(self.db_path),
                "invoice_ref": bill["invoice_ref"],
                "vendor_name": VENDOR_NAME,
                "vendor_email": VENDOR_EMAIL,
                "existing_lines": lines,
                "seed": seed,
            },
            {},
        )

    def _write_ui(
        self,
        *,
        form_open: bool,
        validation_banner: str,
        draft_lines: list[dict[str, Any]],
    ) -> None:
        self.ui_session_path.write_text(
            json.dumps(
                {
                    "form_open": form_open,
                    "validation_banner": validation_banner,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        self.ui_draft_path.write_text(
            json.dumps({"unsaved_lines": draft_lines}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def read(self) -> dict[str, Any] | None:
        """Independently reopen SQLite DB and UI session files to read persisted state."""
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                bill_rows = conn.execute(
                    "SELECT * FROM vendor_bills ORDER BY rowid"
                ).fetchall()
                if not bill_rows:
                    return None
                line_rows = conn.execute(
                    "SELECT line_no, invoice_ref, description, quantity, "
                    "unit_price_cents, tax_bps, line_subtotal_cents, line_tax_cents "
                    "FROM vendor_bill_lines ORDER BY line_no ASC"
                ).fetchall()
            finally:
                conn.close()

            ui_session = json.loads(self.ui_session_path.read_text(encoding="utf-8"))
            ui_draft = json.loads(self.ui_draft_path.read_text(encoding="utf-8"))
            return {
                "bill": dict(bill_rows[0]),
                "other_bills": [dict(r) for r in bill_rows[1:]],
                "lines": [dict(r) for r in line_rows],
                "ui": {
                    "form_open": bool(ui_session["form_open"]),
                    "validation_banner": str(ui_session["validation_banner"]),
                    "unsaved_draft_lines": len(ui_draft.get("unsaved_lines", [])),
                },
            }
        except (OSError, sqlite3.Error, json.JSONDecodeError, KeyError):
            return None

    def act(self, action: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, dict]:
        state = self.read()
        if state is None:
            return None, True, {}

        mistake = action.get("mistake")
        desc = str(action.get("description", "Packing Tape Cartons"))
        qty = int(action.get("quantity", 4))
        unit_price = int(action.get("unit_price_cents", 2250))
        tax_bps = int(action.get("tax_bps", 1000))

        if mistake == "wrong_quantity":
            qty = 3
        elif mistake == "missing_tax_rate":
            tax_bps = 0

        l_sub, l_tax = compute_line_amounts(qty, unit_price, tax_bps)
        draft_entry = {
            "description": desc,
            "quantity": qty,
            "unit_price_cents": unit_price,
            "tax_bps": tax_bps,
            "line_subtotal_cents": l_sub,
            "line_tax_cents": l_tax,
        }

        # Planted mistake: user typed the 3rd line into the form but never clicked Save.
        if mistake == "unsaved_draft":
            self._write_ui(
                form_open=True,
                validation_banner="",
                draft_lines=[draft_entry],
            )
            return self.read(), True, {}

        invoice_ref = state["bill"]["invoice_ref"]
        with closing(sqlite3.connect(self.db_path)) as conn:
            if mistake == "altered_existing_line":
                new_l1_price = int(state["lines"][0]["unit_price_cents"]) + 500
                l1_qty = int(state["lines"][0]["quantity"])
                l1_tax_bps = int(state["lines"][0]["tax_bps"])
                l1_sub, l1_tax = compute_line_amounts(l1_qty, new_l1_price, l1_tax_bps)
                conn.execute(
                    """
                    UPDATE vendor_bill_lines
                    SET unit_price_cents = ?, line_subtotal_cents = ?, line_tax_cents = ?
                    WHERE line_no = 1
                    """,
                    (new_l1_price, l1_sub, l1_tax),
                )

            line_ref = invoice_ref
            if mistake in ("line_on_other_bill", "extra_empty_bill"):
                conn.execute(
                    """
                    INSERT INTO vendor_bills (
                        invoice_ref, vendor_name, vendor_email, currency, status,
                        subtotal_cents, tax_total_cents, grand_total_cents
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        OTHER_BILL_REF,
                        "Juniper Paper Example Ltd.",
                        "billing@example.org",
                        "USD",
                        "draft",
                        0,
                        0,
                        0,
                    ),
                )
            if mistake == "line_on_other_bill":
                # The first bill's totals still count this line, so they look right.
                line_ref = OTHER_BILL_REF

            conn.execute(
                """
                INSERT INTO vendor_bill_lines (
                    line_no, invoice_ref, description, quantity,
                    unit_price_cents, tax_bps, line_subtotal_cents, line_tax_cents
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (3, line_ref, desc, qty, unit_price, tax_bps, l_sub, l_tax),
            )

            if mistake == "duplicate_line_item":
                conn.execute(
                    """
                    INSERT INTO vendor_bill_lines (
                        line_no, invoice_ref, description, quantity,
                        unit_price_cents, tax_bps, line_subtotal_cents, line_tax_cents
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (4, invoice_ref, desc, qty, unit_price, tax_bps, l_sub, l_tax),
                )

            if mistake != "stale_totals":
                row = conn.execute(
                    "SELECT SUM(line_subtotal_cents), SUM(line_tax_cents) "
                    "FROM vendor_bill_lines"
                ).fetchone()
                new_sub = int(row[0] or 0)
                new_tax = int(row[1] or 0)
                conn.execute(
                    """
                    UPDATE vendor_bills
                    SET subtotal_cents = ?, tax_total_cents = ?, grand_total_cents = ?
                    WHERE invoice_ref = ?
                    """,
                    (new_sub, new_tax, new_sub + new_tax, invoice_ref),
                )

            if mistake == "altered_vendor_metadata":
                conn.execute(
                    "UPDATE vendor_bills SET vendor_email = ? WHERE invoice_ref = ?",
                    ("accounts@example.com", invoice_ref),
                )

            conn.commit()

        if mistake == "validation_banner_open":
            self._write_ui(
                form_open=True,
                validation_banner="Tax account mapping requires confirmation",
                draft_lines=[],
            )
        else:
            self._write_ui(form_open=False, validation_banner="", draft_lines=[])

        return self.read(), True, {}


TARGETS = {"odoo_vendor_invoice_workspace": OdooVendorInvoiceWorkspace}

WRONG_ACTIONS = [
    {"mistake": "unsaved_draft"},
    {"mistake": "wrong_quantity"},
    {"mistake": "missing_tax_rate"},
    {"mistake": "stale_totals"},
    {"mistake": "validation_banner_open"},
    {"mistake": "altered_existing_line"},
    {"mistake": "duplicate_line_item"},
    {"mistake": "altered_vendor_metadata"},
    {"mistake": "line_on_other_bill"},
    {"mistake": "extra_empty_bill"},
]


def policy(observation: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Reference baseline policy for deterministic 10-reset CI verification."""
    return {
        "description": "Packing Tape Cartons",
        "quantity": 4,
        "unit_price_cents": 2250,
        "tax_bps": 1000,
    }
