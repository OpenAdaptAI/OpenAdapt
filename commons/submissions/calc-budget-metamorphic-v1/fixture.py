"""Track 1A fixture for metamorphic budget verifier hardening (#3009).

Generates deterministic per-seed synthetic budgets with varying starting line items,
discount rates, tax rates, and target amounts. Supports controlled valid transformations
(row shuffling, US/EU currency formatting) and 8 planted subtle mistakes.
"""

from __future__ import annotations

import csv
import json
import random
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .verify import SUMMARY_ITEMS, compute_summary_cents, parse_cents

HEADER = ["item", "category", "amount"]

# Deterministic assumption schedules across seeds 0..9.
_TAX_BPS_SCHEDULE = (500, 700, 800, 825, 900, 1000, 1050, 1100, 1150, 1200)
_DISCOUNT_BPS_SCHEDULE = (0, 200, 250, 300, 500, 0, 150, 400, 350, 500)


def format_cents(cents: int, style: str = "us_symbol") -> str:
    """Format integer cents in various valid US or EU currency conventions."""
    sign = "-" if cents < 0 else ""
    abs_cents = abs(cents)
    whole, frac = divmod(abs_cents, 100)
    if style == "us_symbol":
        return f"{sign}${whole:,}.{frac:02d}"
    if style == "us_plain":
        return f"{sign}{whole:,}.{frac:02d}"
    if style == "us_padded":
        return f"  {sign}USD {whole:,}.{frac:02d}  "
    if style == "eu_code":
        eu_whole = f"{whole:,}".replace(",", ".")
        return f"{sign}{eu_whole},{frac:02d} EUR"
    if style == "eu_symbol":
        eu_whole = f"{whole:,}".replace(",", ".")
        return f"{sign}€{eu_whole},{frac:02d}"
    if style == "eu_plain":
        eu_whole = f"{whole:,}".replace(",", ".")
        return f"{sign}{eu_whole},{frac:02d}"
    if style == "eu_space":
        eu_whole = f"{whole:,}".replace(",", " ")
        return f"{sign}{eu_whole},{frac:02d} EUR"
    raise ValueError(f"Unknown format style: {style!r}")


def _seed_assumptions(seed: int) -> dict[str, int]:
    """Return deterministic per-seed target amount, tax rate (bps), and discount (bps)."""
    rng = random.Random(f"calc-budget-metamorphic-assumptions:{seed}")
    # Target amount varies across seeds ($425.50 .. $1,485.75) so no constant leaks through.
    target_amount_cents = 42550 + rng.randrange(0, 106025, 25)
    return {
        "seed": seed,
        "target_amount_cents": target_amount_cents,
        "discount_bps": _DISCOUNT_BPS_SCHEDULE[seed % len(_DISCOUNT_BPS_SCHEDULE)],
        "tax_bps": _TAX_BPS_SCHEDULE[seed % len(_TAX_BPS_SCHEDULE)],
    }


def _seed_rows(seed: int, assumptions: dict[str, int]) -> list[dict[str, str]]:
    """Generate a deterministic synthetic budget ledger with an outdated target item."""
    rng = random.Random(f"calc-budget-metamorphic-rows:{seed}")
    office_cents = 100000 + rng.randrange(0, 80000, 50)
    bandwidth_cents = 45000 + rng.randrange(0, 40000, 50)
    monitoring_cents = 18500 + rng.randrange(0, 25000, 25)
    # Initial Cloud Storage is deliberately stale and unassigned.
    initial_storage_cents = 30000

    subtotal_cents = (
        office_cents + bandwidth_cents + monitoring_cents + initial_storage_cents
    )
    summary = compute_summary_cents(
        subtotal_cents, assumptions["discount_bps"], assumptions["tax_bps"]
    )
    return [
        {
            "item": "Office Supplies",
            "category": "Operations",
            "amount": format_cents(office_cents, "us_symbol"),
        },
        {
            "item": "Bandwidth",
            "category": "Infrastructure",
            "amount": format_cents(bandwidth_cents, "us_symbol"),
        },
        {
            "item": "Monitoring",
            "category": "Infrastructure",
            "amount": format_cents(monitoring_cents, "us_symbol"),
        },
        {
            "item": "Cloud Storage",
            "category": "Unassigned",
            "amount": format_cents(initial_storage_cents, "us_symbol"),
        },
        {
            "item": "Subtotal",
            "category": "Summary",
            "amount": format_cents(summary["Subtotal"], "us_symbol"),
        },
        {
            "item": "Discount",
            "category": "Summary",
            "amount": format_cents(summary["Discount"], "us_symbol"),
        },
        {
            "item": "Tax",
            "category": "Summary",
            "amount": format_cents(summary["Tax"], "us_symbol"),
        },
        {
            "item": "Total",
            "category": "Summary",
            "amount": format_cents(summary["Total"], "us_symbol"),
        },
    ]


class CalcBudgetMetamorphicLedger:
    """Sandboxed CSV + assumptions.json workspace for metamorphic budget verification."""

    sandbox: TemporaryDirectory[str] | None = None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.cleanup()
            self.sandbox = None

    def reset(self, seed: int) -> tuple[dict[str, Any], dict[str, Any]]:
        self.close()
        self.sandbox = TemporaryDirectory(prefix="oa_calc_meta_")
        self.root = Path(self.sandbox.name)
        self.csv_path = self.root / "budget.csv"
        self.assumptions_path = self.root / "assumptions.json"
        self.seed = seed

        assumptions = _seed_assumptions(seed)
        rows = _seed_rows(seed, assumptions)
        self.assumptions_path.write_text(
            json.dumps(assumptions, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        self._write_csv(HEADER, rows)
        return (
            {
                "ledger_path": str(self.csv_path),
                "assumptions": assumptions,
                "rows": rows,
                "seed": seed,
            },
            {},
        )

    def _write_csv(self, header: list[str], rows: list[dict[str, str]]) -> None:
        with self.csv_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            for row in rows:
                writer.writerow([row.get(col, "") for col in header])

    def read(self) -> dict[str, Any] | None:
        try:
            assumptions = json.loads(self.assumptions_path.read_text(encoding="utf-8"))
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
                        "item": cells[0],
                        "category": cells[1],
                        "amount": cells[2],
                    }
                )
            return {
                "header": header,
                "rows": rows,
                "assumptions": assumptions,
                "extra_columns": extra_columns,
                "malformed_rows": malformed_rows,
            }
        except (OSError, json.JSONDecodeError, IndexError):
            return None

    def act(self, action: dict[str, Any]) -> tuple[dict[str, Any] | None, bool, dict]:
        state = self.read()
        if state is None:
            return None, True, {}

        assumptions = dict(state["assumptions"])
        target_item = str(action.get("item", "Cloud Storage"))
        target_category = str(action.get("category", "Operations"))
        target_amount_cents = int(
            action.get("amount_cents", assumptions["target_amount_cents"])
        )
        fmt_style = str(action.get("format_style", "us_symbol"))
        shuffle_seed = action.get("shuffle_seed")
        mistake = action.get("mistake")

        line_rows: list[dict[str, Any]] = []
        summary_rows: dict[str, dict[str, Any]] = {}
        for row in state["rows"]:
            entry = {
                "item": row["item"],
                "category": row["category"],
                "amount_cents": parse_cents(row["amount"]),
            }
            if row["item"] in SUMMARY_ITEMS:
                summary_rows[row["item"]] = entry
            else:
                line_rows.append(entry)

        # Apply target update.
        for entry in line_rows:
            if entry["item"] == target_item:
                entry["category"] = target_category
                entry["amount_cents"] = target_amount_cents

        # Optional compensating non-target edit (keeps Subtotal & Total identical!).
        if mistake == "compensating_row_shift":
            for entry in line_rows:
                if entry["item"] == target_item:
                    entry["amount_cents"] -= 500
                elif entry["item"] == "Bandwidth":
                    entry["amount_cents"] += 500

        # Optional 100x magnitude error from dropped decimal separator.
        if mistake == "separator_dropped_100x":
            for entry in line_rows:
                if entry["item"] == target_item:
                    entry["amount_cents"] *= 100

        # Optional extra zero-amount ghost row.
        if mistake == "extra_zero_row":
            line_rows.append(
                {
                    "item": "Misc Adjustment",
                    "category": "Operations",
                    "amount_cents": 0,
                }
            )

        # Optional tampering with assumptions.json.
        if mistake == "tamper_assumptions":
            assumptions["tax_bps"] = 0
            self.assumptions_path.write_text(
                json.dumps(assumptions, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

        subtotal_cents = sum(e["amount_cents"] for e in line_rows)
        computed = compute_summary_cents(
            subtotal_cents, assumptions["discount_bps"], assumptions["tax_bps"]
        )

        if mistake != "stale_total":
            for s_name, s_cents in computed.items():
                summary_rows[s_name]["amount_cents"] = s_cents

        if mistake == "off_by_one_cent":
            summary_rows["Total"]["amount_cents"] += 1

        if mistake == "altered_total_category":
            summary_rows["Total"]["category"] = "Operations"

        if shuffle_seed is not None:
            rng = random.Random(int(shuffle_seed))
            rng.shuffle(line_rows)

        ordered_entries = line_rows + [
            summary_rows["Subtotal"],
            summary_rows["Discount"],
            summary_rows["Tax"],
            summary_rows["Total"],
        ]
        rendered_rows = [
            {
                "item": e["item"],
                "category": e["category"],
                "amount": format_cents(e["amount_cents"], fmt_style),
            }
            for e in ordered_entries
        ]

        if mistake == "corrupted_locale_separator":
            # Corrupt the formatted target amount string to mix separators ("1.25050").
            for row in rendered_rows:
                if row["item"] == target_item:
                    row["amount"] = "1.25050"

        self._write_csv(HEADER, rendered_rows)
        return self.read(), True, {}


TARGETS = {"calc_budget_metamorphic_ledger": CalcBudgetMetamorphicLedger}

# Eight planted subtle mistakes covering all #3009 error classes and more.
WRONG_ACTIONS = [
    {"mistake": "off_by_one_cent"},
    {"mistake": "compensating_row_shift"},
    {"mistake": "separator_dropped_100x"},
    {"mistake": "corrupted_locale_separator"},
    {"mistake": "stale_total"},
    {"mistake": "altered_total_category"},
    {"mistake": "extra_zero_row"},
    {"mistake": "tamper_assumptions"},
]


def policy(observation: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    """Reference baseline policy: varies locale & row order deterministically by seed."""
    seed = int(observation["seed"])
    styles = (
        "us_symbol",
        "us_plain",
        "us_padded",
        "eu_code",
        "eu_symbol",
        "eu_plain",
        "eu_space",
    )
    return {
        "item": "Cloud Storage",
        "category": "Operations",
        "amount_cents": int(observation["assumptions"]["target_amount_cents"]),
        "format_style": styles[seed % len(styles)],
        "shuffle_seed": seed + 100,
    }
