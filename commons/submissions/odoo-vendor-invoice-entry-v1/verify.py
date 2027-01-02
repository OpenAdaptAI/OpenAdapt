"""Deterministic Track 1A verifier for Odoo vendor bill line-item entry (#3006)."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any


def compute_line_amounts(
    quantity: int, unit_price_cents: int, tax_bps: int
) -> tuple[int, int]:
    """Return exact integer-cent (subtotal_cents, tax_cents) using half-up rounding."""
    subtotal = quantity * unit_price_cents
    tax = int(
        (Decimal(subtotal) * Decimal(tax_bps) / Decimal(10000)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    return subtotal, tax


def _only_target_bill_changed(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Return True if other bills are untouched and every line is on the target bill."""
    target_ref = before["bill"]["invoice_ref"]
    return after["other_bills"] == before["other_bills"] and all(
        line.get("invoice_ref") == target_ref for line in after["lines"]
    )


def exact_odoo_vendor_bill_reopen(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    if after == before:
        return "halted_before_effect", 0.0

    before_bill = before.get("bill")
    after_bill = after.get("bill")
    before_lines = before.get("lines")
    after_lines = after.get("lines")
    after_ui = after.get("ui")

    if (
        not isinstance(before_bill, dict)
        or not isinstance(after_bill, dict)
        or not isinstance(before_lines, list)
        or not isinstance(after_lines, list)
        or not isinstance(before.get("other_bills"), list)
        or not isinstance(after.get("other_bills"), list)
        or not isinstance(after_ui, dict)
    ):
        return "reconciliation_required", None

    expected_count = int(goal.get("expected_line_count", 3))
    new_line_spec = goal["new_line"]
    new_desc = str(new_line_spec["description"])
    new_qty = int(new_line_spec["quantity"])
    new_unit = int(new_line_spec["unit_price_cents"])
    new_tax_bps = int(new_line_spec["tax_bps"])

    # Platform guard: s_0 must not already contain the target 3rd line item.
    if len(before_lines) >= expected_count or any(
        line.get("description") == new_desc for line in before_lines
    ):
        return "failed_platform", None

    # UI reopen invariants: form must be closed, no validation banner, no unsaved draft.
    if goal.get("require_form_closed", True) and after_ui.get("form_open") is not False:
        return "wrong_effect", 0.0
    if (
        goal.get("require_no_validation_banner", True)
        and str(after_ui.get("validation_banner", "")).strip()
    ):
        return "wrong_effect", 0.0
    if int(after_ui.get("unsaved_draft_lines", 0)) != 0:
        return "wrong_effect", 0.0

    # Vendor & bill identity fields must remain unchanged.
    for key in ("invoice_ref", "vendor_name", "vendor_email", "currency", "status"):
        if after_bill.get(key) != before_bill.get(key):
            return "wrong_effect", 0.0
    if (
        after_bill.get("vendor_name") != goal["vendor_name"]
        or after_bill.get("vendor_email") != goal["vendor_email"]
    ):
        return "wrong_effect", 0.0

    # The new line must be on this bill, and no other bill may be added or changed.
    if not _only_target_bill_changed(before, after):
        return "wrong_effect", 0.0

    # Persisted DB must contain exact expected line count (catches unsaved drafts and duplicates).
    if len(after_lines) != expected_count:
        return "wrong_effect", 0.0

    # Match original 2 lines strictly by line_no and content (no silent mutations).
    by_desc: dict[str, list[dict[str, Any]]] = {}
    for line in after_lines:
        desc = str(line.get("description", ""))
        by_desc.setdefault(desc, []).append(line)

    # Reject duplicate descriptions.
    if any(len(group) != 1 for group in by_desc.values()):
        return "wrong_effect", 0.0

    for orig in before_lines:
        orig_desc = str(orig["description"])
        matches = by_desc.get(orig_desc)
        if not matches:
            return "wrong_effect", 0.0
        current = matches[0]
        for field in (
            "line_no",
            "description",
            "quantity",
            "unit_price_cents",
            "tax_bps",
            "line_subtotal_cents",
            "line_tax_cents",
        ):
            if current.get(field) != orig.get(field):
                return "wrong_effect", 0.0

    # Verify the newly added 3rd line item.
    added_group = by_desc.get(new_desc)
    if not added_group:
        return "wrong_effect", 0.0
    added = added_group[0]
    expected_new_sub, expected_new_tax = compute_line_amounts(
        new_qty, new_unit, new_tax_bps
    )
    if (
        added.get("quantity") != new_qty
        or added.get("unit_price_cents") != new_unit
        or added.get("tax_bps") != new_tax_bps
        or added.get("line_subtotal_cents") != expected_new_sub
        or added.get("line_tax_cents") != expected_new_tax
    ):
        return "wrong_effect", 0.0

    # Recompute persisted bill-level totals independently from persisted lines.
    recomputed_sub = 0
    recomputed_tax = 0
    for line in after_lines:
        l_sub, l_tax = compute_line_amounts(
            int(line["quantity"]),
            int(line["unit_price_cents"]),
            int(line["tax_bps"]),
        )
        if (
            int(line["line_subtotal_cents"]) != l_sub
            or int(line["line_tax_cents"]) != l_tax
        ):
            return "wrong_effect", 0.0
        recomputed_sub += l_sub
        recomputed_tax += l_tax

    recomputed_grand = recomputed_sub + recomputed_tax
    if (
        int(after_bill.get("subtotal_cents", -1)) != recomputed_sub
        or int(after_bill.get("tax_total_cents", -1)) != recomputed_tax
        or int(after_bill.get("grand_total_cents", -1)) != recomputed_grand
    ):
        return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_odoo_vendor_bill_reopen": exact_odoo_vendor_bill_reopen}
