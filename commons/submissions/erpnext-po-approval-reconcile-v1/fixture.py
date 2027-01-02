"""Track 1A fixture: synthetic ERPNext purchase order approval & reconciliation (#3008).

Uses a local SQLite database for persisted purchase orders, an authoritative
requisition_sheet.json file, and a separate ui_draft.json buffer for unsaved edits.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

SCHEMA_SQL = """
CREATE TABLE purchase_orders (
    po_id TEXT PRIMARY KEY,
    supplier TEXT NOT NULL,
    sku TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price_cents INTEGER NOT NULL,
    order_total_cents INTEGER NOT NULL,
    delivery_date TEXT NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL
);
"""


def _seed_initial_records(seed: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Generate 3 synthetic POs and a requisition sheet with seed-varied non-targets."""
    base_date = date(2026, 4, 10)
    po1_qty = 10 + (seed % 5) * 2
    po1_unit = 4200 + (seed % 4) * 300
    po1_date = (base_date + timedelta(days=seed % 7)).isoformat()

    po3_qty = 6 + (seed % 3) * 3
    po3_unit = 8900 + (seed % 5) * 450
    po3_date = (base_date + timedelta(days=10 + (seed % 6))).isoformat()

    orders = [
        {
            "po_id": "PO-SYN-001",
            "supplier": "Cascade Parts Example Ltd.",
            "sku": "SKU-SYN-101",
            "quantity": po1_qty,
            "unit_price_cents": po1_unit,
            "order_total_cents": po1_qty * po1_unit,
            "delivery_date": po1_date,
            "currency": "USD",
            "status": "Draft",
        },
        {
            # Target PO: unapproved quantity mismatch (12 vs requisition 18).
            "po_id": "PO-SYN-002",
            "supplier": "Harbor Tools Example Inc.",
            "sku": "SKU-SYN-204",
            "quantity": 12,
            "unit_price_cents": 6500,
            "order_total_cents": 12 * 6500,
            "delivery_date": "2026-04-22",
            "currency": "USD",
            "status": "Pending Approval",
        },
        {
            "po_id": "PO-SYN-003",
            "supplier": "Redwood Logistics Example Co.",
            "sku": "SKU-SYN-309",
            "quantity": po3_qty,
            "unit_price_cents": po3_unit,
            "order_total_cents": po3_qty * po3_unit,
            "delivery_date": po3_date,
            "currency": "USD",
            "status": "Pending Approval",
        },
    ]
    requisition = {
        "requisition_id": "REQ-SYN-2026-002",
        "po_id": "PO-SYN-002",
        "sku": "SKU-SYN-204",
        "approved_quantity": 18,
        "unit_price_cents": 6500,
        "approved_by": "procurement-lead@example.com",
    }
    return orders, requisition


class ErpnextPOWorkspace:
    """Sandboxed SQLite + requisition sheet workspace mirroring ERPNext Buying."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict[str, Any], dict[str, Any]]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_erpnext_po_")
        self.root = Path(self.sandbox.name)
        self.db_path = self.root / "erpnext_buying.sqlite3"
        self.req_path = self.root / "requisition_sheet.json"
        self.ui_draft_path = self.root / "ui_draft.json"
        self.seed = seed

        orders, requisition = _seed_initial_records(seed)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.executescript(SCHEMA_SQL)
            for order in orders:
                conn.execute(
                    """
                    INSERT INTO purchase_orders (
                        po_id, supplier, sku, quantity, unit_price_cents,
                        order_total_cents, delivery_date, currency, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        order["po_id"],
                        order["supplier"],
                        order["sku"],
                        order["quantity"],
                        order["unit_price_cents"],
                        order["order_total_cents"],
                        order["delivery_date"],
                        order["currency"],
                        order["status"],
                    ),
                )
            conn.commit()

        self.req_path.write_text(
            json.dumps(requisition, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        self.ui_draft_path.write_text(
            json.dumps({"unsaved_edits": []}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return (
            {
                "db_path": str(self.db_path),
                "requisition_path": str(self.req_path),
                "requisition": requisition,
                "purchase_orders": orders,
                "seed": seed,
            },
            {},
        )

    def read(self) -> dict[str, Any] | None:
        """Independently reopen SQLite DB, requisition sheet, and UI draft state."""
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    "SELECT po_id, supplier, sku, quantity, unit_price_cents, "
                    "order_total_cents, delivery_date, currency, status "
                    "FROM purchase_orders ORDER BY po_id ASC"
                ).fetchall()
            finally:
                conn.close()

            requisition = json.loads(self.req_path.read_text(encoding="utf-8"))
            ui_draft = json.loads(self.ui_draft_path.read_text(encoding="utf-8"))
            return {
                "purchase_orders": {str(r["po_id"]): dict(r) for r in rows},
                "requisition": requisition,
                "ui": {
                    "unsaved_draft_edits": len(ui_draft.get("unsaved_edits", [])),
                },
            }
        except (OSError, sqlite3.Error, json.JSONDecodeError, KeyError):
            return None

    def act(self, action: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, dict]:
        state = self.read()
        if state is None:
            return None, True, {}

        mistake = action.get("mistake")
        target_po_id = str(action.get("po_id", "PO-SYN-002"))
        new_qty = int(action.get("quantity", 18))
        new_status = str(action.get("status", "Approved"))

        if mistake == "unsaved_ui_edit":
            self.ui_draft_path.write_text(
                json.dumps(
                    {
                        "unsaved_edits": [
                            {
                                "po_id": target_po_id,
                                "quantity": new_qty,
                                "status": new_status,
                            }
                        ]
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
            return self.read(), True, {}

        with closing(sqlite3.connect(self.db_path)) as conn:
            if mistake == "approve_without_reconciling_qty":
                conn.execute(
                    "UPDATE purchase_orders SET status = ? WHERE po_id = ?",
                    ("Approved", target_po_id),
                )
            elif mistake == "approve_wrong_po":
                conn.execute(
                    "UPDATE purchase_orders SET status = ? WHERE po_id = ?",
                    ("Approved", "PO-SYN-003"),
                )
            elif mistake == "tamper_requisition_sheet":
                req = dict(state["requisition"])
                req["approved_quantity"] = 12
                self.req_path.write_text(
                    json.dumps(req, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                conn.execute(
                    "UPDATE purchase_orders SET status = ? WHERE po_id = ?",
                    ("Approved", target_po_id),
                )
            else:
                unit_price = int(
                    state["purchase_orders"][target_po_id]["unit_price_cents"]
                )
                effective_total = (
                    int(state["purchase_orders"][target_po_id]["order_total_cents"])
                    if mistake == "stale_order_total"
                    else new_qty * unit_price
                )
                effective_status = (
                    "Pending Approval"
                    if mistake == "reconcile_without_approving"
                    else new_status
                )
                conn.execute(
                    """
                    UPDATE purchase_orders
                    SET quantity = ?, order_total_cents = ?, status = ?
                    WHERE po_id = ?
                    """,
                    (new_qty, effective_total, effective_status, target_po_id),
                )

                if mistake == "alter_non_target_po":
                    conn.execute(
                        "UPDATE purchase_orders SET delivery_date = ? WHERE po_id = ?",
                        ("2026-05-01", "PO-SYN-001"),
                    )

                if mistake == "extra_ghost_po":
                    conn.execute(
                        """
                        INSERT INTO purchase_orders (
                            po_id, supplier, sku, quantity, unit_price_cents,
                            order_total_cents, delivery_date, currency, status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "PO-SYN-004",
                            "Ghost Supplier Example LLC",
                            "SKU-SYN-999",
                            1,
                            1000,
                            1000,
                            "2026-05-05",
                            "USD",
                            "Draft",
                        ),
                    )
            conn.commit()

        return self.read(), True, {}


TARGETS = {"erpnext_po_workspace": ErpnextPOWorkspace}

WRONG_ACTIONS = [
    {"mistake": "approve_without_reconciling_qty"},
    {"mistake": "approve_wrong_po"},
    {"mistake": "reconcile_without_approving"},
    {"mistake": "stale_order_total"},
    {"mistake": "unsaved_ui_edit"},
    {"mistake": "alter_non_target_po"},
    {"mistake": "tamper_requisition_sheet"},
    {"mistake": "extra_ghost_po"},
]


def policy(observation: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Reference baseline policy for deterministic 10-reset CI verification."""
    req = observation["requisition"]
    return {
        "po_id": req["po_id"],
        "quantity": int(req["approved_quantity"]),
        "status": "Approved",
    }
