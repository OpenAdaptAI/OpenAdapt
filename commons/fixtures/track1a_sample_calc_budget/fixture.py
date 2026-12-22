"""Working Track 1A OpenEnv 1.0 fixture: synthetic LibreOffice Calc budget ledger."""

from __future__ import annotations

import csv
from pathlib import Path
from tempfile import TemporaryDirectory


def _seed_rows(seed: int) -> list[dict[str, str]]:
    """Generate a deterministic, 100% synthetic monthly budget ledger per seed."""
    # Vary baseline non-target rows cleanly by seed to verify seed-aware determinism.
    office_cents = 15000 + (seed % 5) * 1000
    bandwidth_cents = 22000 + (seed % 3) * 500
    initial_storage_cents = 30000
    initial_total = office_cents + bandwidth_cents + initial_storage_cents
    return [
        {
            "item": "Office Supplies",
            "category": "Operations",
            "amount_cents": str(office_cents),
        },
        {
            "item": "Bandwidth",
            "category": "Infrastructure",
            "amount_cents": str(bandwidth_cents),
        },
        {
            "item": "Cloud Storage",
            "category": "Unassigned",
            "amount_cents": str(initial_storage_cents),
        },
        {
            "item": "Total",
            "category": "Summary",
            "amount_cents": str(initial_total),
        },
    ]


class CalcBudgetLedger:
    """Resettable sandboxed CSV ledger mirroring a LibreOffice Calc budget sheet."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict, dict]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_calc_budget_")
        self.root = Path(self.sandbox.name)
        self.csv_path = self.root / "budget.csv"
        self.seed = seed
        rows = _seed_rows(seed)
        self._write_rows(rows)
        return {"ledger_path": str(self.csv_path), "rows": rows, "seed": seed}, {}

    def _write_rows(self, rows: list[dict[str, str]]) -> None:
        with self.csv_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=["item", "category", "amount_cents"])
            writer.writeheader()
            writer.writerows(rows)

    def read(self) -> dict[str, dict[str, object]] | None:
        try:
            with self.csv_path.open("r", encoding="utf-8", newline="") as f:
                reader = csv.DictReader(f)
                result: dict[str, dict[str, object]] = {}
                for row in reader:
                    result[row["item"]] = {
                        "category": row["category"],
                        "amount_cents": int(row["amount_cents"]),
                    }
                return result
        except (OSError, KeyError, ValueError):
            return None

    def act(self, action: dict) -> tuple[dict | None, bool, dict]:
        state = self.read()
        if state is None:
            return None, True, {}
        item = action["item"]
        if item in state:
            state[item]["category"] = action["category"]
            state[item]["amount_cents"] = int(action["amount_cents"])
        if action.get("recompute_total", False):
            line_sum = sum(
                int(v["amount_cents"]) for k, v in state.items() if k != "Total"
            )
            state["Total"]["amount_cents"] = line_sum
        elif "total_override_cents" in action:
            state["Total"]["amount_cents"] = int(action["total_override_cents"])

        ordered = [
            {
                "item": name,
                "category": str(vals["category"]),
                "amount_cents": str(vals["amount_cents"]),
            }
            for name, vals in state.items()
        ]
        self._write_rows(ordered)
        return self.read(), True, {}


TARGETS = {"calc_budget_ledger": CalcBudgetLedger}

# Planted wrong action: updates the row amount/category but forgets to recompute Total.
WRONG_ACTION = {
    "item": "Cloud Storage",
    "category": "Operations",
    "amount_cents": 45000,
    "recompute_total": False,
}


def policy(observation: dict, info: dict) -> dict:
    """Reference baseline policy for deterministic 10-reset CI verification."""
    return {
        "item": "Cloud Storage",
        "category": "Operations",
        "amount_cents": 45000,
        "recompute_total": True,
    }
