"""Track 1A fixture: synthetic 10-row monthly expense ledger reconciliation (#3000)."""

from __future__ import annotations

import csv
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

HEADER = ["expense_id", "description", "category", "amount"]


def _fmt_cents(cents: int) -> str:
    whole, frac = divmod(cents, 100)
    return f"{whole}.{frac:02d}"


def _seed_rows(seed: int) -> list[dict[str, str]]:
    """Generate 10 synthetic monthly expense rows plus an outdated Total row."""
    # Vary four non-target line items deterministically by seed.
    compute_cents = 142000 + (seed % 5) * 3500
    printer_cents = 18500 + (seed % 4) * 1250
    hotel_cents = 41200 + (seed % 3) * 2750
    dns_cents = 9400 + (seed % 6) * 500

    base_items: list[tuple[str, str, str, int]] = [
        ("EXP-001", "Office Paper & Toner", "Operations", printer_cents),
        ("EXP-002", "Cloud Compute Nodes", "Infrastructure", compute_cents),
        ("EXP-003", "Regional Airfare", "Travel", 52800),
        ("EXP-004", "Managed DNS & TLS", "Infrastructure", dns_cents),
        ("EXP-005", "Team Catering Lunch", "Operations", 31450),
        ("EXP-006", "Airport Shuttle", "Travel", 6800),
        # Target row: miscategorized under Operations with stale amount (185.00).
        ("EXP-007", "Regional Rail Pass", "Operations", 18500),
        ("EXP-008", "Object Storage Tier", "Infrastructure", 27900),
        ("EXP-009", "Conference Lodging", "Travel", hotel_cents),
        ("EXP-010", "Courier Postage", "Operations", 12250),
    ]
    # Deliberately stale Total (-35.00 behind starting sum).
    stale_total_cents = sum(amt for _, _, _, amt in base_items) - 3500

    rows = [
        {
            "expense_id": eid,
            "description": desc,
            "category": cat,
            "amount": _fmt_cents(amt),
        }
        for eid, desc, cat, amt in base_items
    ]
    rows.append(
        {
            "expense_id": "Total",
            "description": "Monthly Expense Total",
            "category": "Summary",
            "amount": _fmt_cents(stale_total_cents),
        }
    )
    return rows


class CalcExpenseLedger:
    """Sandboxed CSV expense ledger mirroring a LibreOffice Calc monthly sheet."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict[str, Any], dict[str, Any]]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_calc_expense_")
        self.root = Path(self.sandbox.name)
        self.csv_path = self.root / "monthly_expenses.csv"
        self.seed = seed
        rows = _seed_rows(seed)
        self._write_rows(rows)
        return {"ledger_path": str(self.csv_path), "rows": rows, "seed": seed}, {}

    def _write_rows(self, rows: list[dict[str, str]]) -> None:
        with self.csv_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(HEADER)
            for row in rows:
                writer.writerow([row.get(col, "") for col in HEADER])

    def read(self) -> dict[str, Any] | None:
        try:
            with self.csv_path.open("r", encoding="utf-8", newline="") as f:
                raw_rows = list(csv.reader(f))
            if not raw_rows:
                return None
            header = raw_rows[0]
            rows: list[dict[str, str]] = []
            extra_columns: list[int] = []
            malformed_rows: list[int] = []
            for idx, cells in enumerate(raw_rows[1:], start=2):
                if len(cells) > len(HEADER):
                    extra_columns.append(idx)
                elif len(cells) < len(HEADER):
                    malformed_rows.append(idx)
                    continue
                rows.append(
                    {
                        "expense_id": cells[0],
                        "description": cells[1],
                        "category": cells[2],
                        "amount": cells[3],
                    }
                )
            return {
                "header": header,
                "rows": rows,
                "extra_columns": extra_columns,
                "malformed_rows": malformed_rows,
            }
        except (OSError, IndexError):
            return None

    def act(self, action: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, dict]:
        state = self.read()
        if state is None:
            return None, True, {}

        rows = [dict(r) for r in state["rows"]]
        target_id = str(action.get("expense_id", "EXP-007"))
        target_category = str(action.get("category", "Travel"))
        target_amount_cents = int(action.get("amount_cents", 24550))
        mistake = action.get("mistake")

        def to_cents(val: str) -> int:
            whole, frac = val.split(".")
            return int(whole) * 100 + int(frac)

        if mistake == "duplicate_row_shadowing":
            # Leave original stale EXP-007 row intact and append a second EXP-007 row.
            total_row = rows.pop()
            rows.append(
                {
                    "expense_id": target_id,
                    "description": "Regional Rail Pass",
                    "category": target_category,
                    "amount": _fmt_cents(target_amount_cents),
                }
            )
            line_sum = sum(to_cents(r["amount"]) for r in rows)
            total_row["amount"] = _fmt_cents(line_sum)
            rows.append(total_row)
            self._write_rows(rows)
            return self.read(), True, {}

        for row in rows:
            if row["expense_id"] == target_id:
                if mistake != "wrong_category":
                    row["category"] = target_category
                if mistake != "wrong_amount":
                    row["amount"] = _fmt_cents(target_amount_cents)

        if mistake == "compensating_non_target_edit":
            for row in rows:
                if row["expense_id"] == target_id:
                    row["amount"] = _fmt_cents(target_amount_cents - 1000)
                elif row["expense_id"] == "EXP-002":
                    row["amount"] = _fmt_cents(to_cents(row["amount"]) + 1000)

        if mistake == "extra_ghost_row":
            total_row = rows.pop()
            rows.append(
                {
                    "expense_id": "EXP-011",
                    "description": "Rounding Placeholder",
                    "category": "Operations",
                    "amount": "0.00",
                }
            )
            rows.append(total_row)

        if mistake != "stale_total":
            line_sum = sum(
                to_cents(r["amount"]) for r in rows if r["expense_id"] != "Total"
            )
            if mistake == "off_by_one_cent":
                line_sum += 1
            for row in rows:
                if row["expense_id"] == "Total":
                    row["amount"] = _fmt_cents(line_sum)

        if mistake == "altered_total_category":
            for row in rows:
                if row["expense_id"] == "Total":
                    row["category"] = "Travel"

        self._write_rows(rows)
        return self.read(), True, {}


TARGETS = {"calc_expense_ledger": CalcExpenseLedger}

WRONG_ACTIONS = [
    {"mistake": "stale_total"},
    {"mistake": "wrong_category"},
    {"mistake": "wrong_amount"},
    {"mistake": "off_by_one_cent"},
    {"mistake": "compensating_non_target_edit"},
    {"mistake": "altered_total_category"},
    {"mistake": "duplicate_row_shadowing"},
    {"mistake": "extra_ghost_row"},
]


def policy(observation: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Reference baseline policy for deterministic 10-reset CI verification."""
    return {
        "expense_id": "EXP-007",
        "category": "Travel",
        "amount_cents": 24550,
    }
