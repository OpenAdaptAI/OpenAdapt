"""Metamorphic Track 1A verifier for budget reconciliation across row order, locale, and seeds.

Accepts mathematically equivalent outputs under:
- Row-order permutations (line items and summary rows in any order).
- US and EU currency/number formatting (e.g. `$1,250.50`, `1,250.50`, `1.250,50 EUR`,
  `€1.250,50`, `1.250,50`, `1 250,50 EUR`, with optional whitespace).
- Deterministic per-seed assumption perturbations (starting amounts, discount, tax, target).

Rejects subtle mistakes:
- Off-by-one-cent drift in Subtotal, Discount, Tax, or Total.
- Compensating non-target row edits that preserve the final Total.
- Locale separator corruption (`1.25050`, `1,250,50`, `1.250.50`, dropped separators).
- Stale summary rows, altered summary categories, duplicate/extra/missing rows,
  corrupted CSV headers/columns, or tampered assumptions.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

EXPECTED_HEADER = ["item", "category", "amount"]
SUMMARY_ITEMS = frozenset({"Subtotal", "Discount", "Tax", "Total"})

_CURRENCY_PREFIX_RE = re.compile(
    r"^(?P<sign>[+-]\s*)?(?P<cur>\$|€|£|USD|EUR|GBP)(?:\s+)?(?P<rest>.+)$",
    re.IGNORECASE,
)
_CURRENCY_SUFFIX_RE = re.compile(
    r"^(?P<rest>.+?)(?:\s+)?(?P<cur>\$|€|£|USD|EUR|GBP)$",
    re.IGNORECASE,
)

# Exact, unambiguous numeric grammars (unsigned portion).
_PLAIN_INT_RE = re.compile(r"^\d+$")
_US_DEC_RE = re.compile(r"^\d+\.\d{1,2}$")
_EU_DEC_RE = re.compile(r"^\d+,\d{1,2}$")
_US_THOUSANDS_RE = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?$")
_EU_DOT_THOUSANDS_RE = re.compile(r"^\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?$")
_SPACE_THOUSANDS_RE = re.compile(r"^\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?$")


def _currency_family(token: str | None) -> str | None:
    if token is None:
        return None
    low = token.lower()
    if low in ("$", "usd"):
        return "usd"
    if low in ("€", "eur"):
        return "eur"
    if low in ("£", "gbp"):
        return "gbp"
    return None


def _parts_to_cents(whole_digits: str, frac_digits: str) -> int:
    frac = frac_digits.ljust(2, "0") if frac_digits else "00"
    return int(whole_digits) * 100 + int(frac)


def parse_cents(text: str) -> int:
    """Parse a US or EU formatted currency string into an exact integer number of cents.

    Raises ValueError on empty, ambiguous, or locale-corrupted strings (such as
    `1.25050`, `1,250,50`, `1.250.50`, or conflicting currency/separator mixes).
    """
    if not isinstance(text, str):
        raise ValueError(f"Amount must be a string, got {type(text).__name__}")
    raw = text.strip()
    if not raw:
        raise ValueError("Empty amount string")

    sign = 1
    currency_token: str | None = None

    pre = _CURRENCY_PREFIX_RE.match(raw)
    suf = _CURRENCY_SUFFIX_RE.match(raw)
    if pre and suf:
        raise ValueError(f"Conflicting prefix and suffix currency markers: {text!r}")

    body = raw
    if pre:
        if pre.group("sign") and pre.group("sign").strip() == "-":
            sign = -1
        currency_token = pre.group("cur")
        body = pre.group("rest").strip()
    elif suf:
        currency_token = suf.group("cur")
        body = suf.group("rest").strip()

    if body.startswith("-"):
        if sign == -1:
            raise ValueError(f"Duplicate sign in amount: {text!r}")
        sign = -1
        body = body[1:].strip()
    elif body.startswith("+"):
        body = body[1:].strip()

    if not body:
        raise ValueError(f"Missing numeric digits in amount: {text!r}")

    family = _currency_family(currency_token)

    if _PLAIN_INT_RE.fullmatch(body):
        cents = int(body) * 100
    elif _US_DEC_RE.fullmatch(body):
        whole, frac = body.split(".")
        cents = _parts_to_cents(whole, frac)
    elif _EU_DEC_RE.fullmatch(body):
        if family in ("usd", "gbp"):
            raise ValueError(
                f"EU decimal comma incompatible with {currency_token}: {text!r}"
            )
        whole, frac = body.split(",")
        cents = _parts_to_cents(whole, frac)
    elif _US_THOUSANDS_RE.fullmatch(body):
        if "." in body:
            whole_part, frac = body.split(".")
        else:
            whole_part, frac = body, ""
        cents = _parts_to_cents(whole_part.replace(",", ""), frac)
    elif _EU_DOT_THOUSANDS_RE.fullmatch(body):
        if family in ("usd", "gbp"):
            raise ValueError(
                f"EU dot-thousands separator incompatible with {currency_token}: {text!r}"
            )
        if "," in body:
            whole_part, frac = body.split(",")
        else:
            whole_part, frac = body, ""
        cents = _parts_to_cents(whole_part.replace(".", ""), frac)
    elif _SPACE_THOUSANDS_RE.fullmatch(body):
        normalized = body.replace(" ", "").replace("\u00a0", "").replace("\u202f", "")
        if "," in normalized:
            if family in ("usd", "gbp"):
                raise ValueError(
                    f"EU decimal comma incompatible with {currency_token}: {text!r}"
                )
            whole_part, frac = normalized.split(",")
        elif "." in normalized:
            whole_part, frac = normalized.split(".")
        else:
            whole_part, frac = normalized, ""
        cents = _parts_to_cents(whole_part, frac)
    else:
        raise ValueError(f"Invalid or locale-corrupted amount format: {text!r}")

    return sign * cents


def compute_summary_cents(
    subtotal_cents: int,
    discount_bps: int,
    tax_bps: int,
) -> dict[str, int]:
    """Compute exact integer-cent Subtotal, Discount, Tax, and Total (half-up rounding)."""
    discount_cents = int(
        (Decimal(subtotal_cents) * Decimal(discount_bps) / Decimal(10000)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    taxable_cents = subtotal_cents - discount_cents
    tax_cents = int(
        (Decimal(taxable_cents) * Decimal(tax_bps) / Decimal(10000)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    total_cents = taxable_cents + tax_cents
    return {
        "Subtotal": subtotal_cents,
        "Discount": -discount_cents if discount_cents else 0,
        "Tax": tax_cents,
        "Total": total_cents,
    }


def _parse_table(state: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    """Parse raw CSV rows into an order-independent mapping with exact integer cents."""
    if not isinstance(state, dict):
        return None
    if state.get("header") != EXPECTED_HEADER:
        return None
    if state.get("extra_columns") or state.get("malformed_rows"):
        return None
    rows = state.get("rows")
    if not isinstance(rows, list) or not rows:
        return None

    parsed: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        item = str(row.get("item", "")).strip()
        category = str(row.get("category", "")).strip()
        raw_amount = row.get("amount")
        if not item or not category or item in parsed:
            return None
        try:
            cents = parse_cents(str(raw_amount))
        except ValueError:
            return None
        parsed[item] = {"category": category, "amount_cents": cents}
    return parsed


def metamorphic_budget_reconcile(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    if after == before:
        return "halted_before_effect", 0.0

    before_assumptions = before.get("assumptions")
    after_assumptions = after.get("assumptions")
    if not isinstance(before_assumptions, dict) or not isinstance(
        after_assumptions, dict
    ):
        return "reconciliation_required", None

    # Agents may not tamper with the seed's assumption parameters.
    if after_assumptions != before_assumptions:
        return "wrong_effect", 0.0

    before_table = _parse_table(before)
    if before_table is None:
        return "reconciliation_required", None

    after_table = _parse_table(after)
    if after_table is None:
        return "wrong_effect", 0.0

    target_item = str(goal["target_item"])
    target_category = str(goal["target_category"])

    if goal.get("use_seed_assumptions", False):
        target_amount_cents = int(before_assumptions["target_amount_cents"])
        discount_bps = int(before_assumptions.get("discount_bps", 0))
        tax_bps = int(before_assumptions.get("tax_bps", 0))
    else:
        target_amount_cents = int(goal["target_amount_cents"])
        discount_bps = int(goal.get("discount_bps", 0))
        tax_bps = int(goal.get("tax_bps", 0))

    if target_item not in before_table or not SUMMARY_ITEMS.issubset(before_table):
        return "reconciliation_required", None

    # Ensure s_0 does not already equal the goal state.
    before_target = before_table[target_item]
    before_subtotal = sum(
        vals["amount_cents"]
        for name, vals in before_table.items()
        if name not in SUMMARY_ITEMS
    )
    before_expected_summary = compute_summary_cents(
        before_subtotal, discount_bps, tax_bps
    )
    if (
        before_target["category"] == target_category
        and before_target["amount_cents"] == target_amount_cents
        and all(
            before_table[k]["amount_cents"] == v
            for k, v in before_expected_summary.items()
        )
    ):
        return "failed_platform", None

    # Exact item-key set equality (blocks added ghost rows and deleted rows),
    # while remaining completely invariant to row ordering.
    if set(after_table.keys()) != set(before_table.keys()):
        return "wrong_effect", 0.0

    # Non-target line items must preserve exact category and exact cent value
    # (invariant to US/EU formatting and row ordering).
    for name, before_vals in before_table.items():
        if name == target_item or name in SUMMARY_ITEMS:
            continue
        if after_table[name] != before_vals:
            return "wrong_effect", 0.0

    # Target item must match target category and exact target cents.
    after_target = after_table[target_item]
    if (
        after_target["category"] != target_category
        or after_target["amount_cents"] != target_amount_cents
    ):
        return "wrong_effect", 0.0

    # Summary rows must keep their original category ("Summary") and exact computed cents.
    line_subtotal = sum(
        vals["amount_cents"]
        for name, vals in after_table.items()
        if name not in SUMMARY_ITEMS
    )
    expected_summary = compute_summary_cents(line_subtotal, discount_bps, tax_bps)

    for summary_name, expected_cents in expected_summary.items():
        if (
            after_table[summary_name]["category"]
            != before_table[summary_name]["category"]
        ):
            return "wrong_effect", 0.0
        if goal.get("require_exact_total", True):
            if after_table[summary_name]["amount_cents"] != expected_cents:
                return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"metamorphic_budget_reconcile": metamorphic_budget_reconcile}
