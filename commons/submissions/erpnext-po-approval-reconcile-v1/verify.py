"""Deterministic Track 1A verifier for ERPNext purchase order reconciliation (#3008)."""

from __future__ import annotations

from typing import Any


def exact_erpnext_po_reconcile(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    goal: dict[str, Any],
) -> tuple[str, float | None]:
    if before is None or after is None:
        return "reconciliation_required", None

    if after == before:
        return "halted_before_effect", 0.0

    before_pos = before.get("purchase_orders")
    after_pos = after.get("purchase_orders")
    before_req = before.get("requisition")
    after_req = after.get("requisition")
    after_ui = after.get("ui")

    if (
        not isinstance(before_pos, dict)
        or not isinstance(after_pos, dict)
        or not isinstance(before_req, dict)
        or not isinstance(after_req, dict)
        or not isinstance(after_ui, dict)
    ):
        return "reconciliation_required", None

    target_po_id = str(goal["target_po_id"])
    expected_status = str(goal["expected_status"])
    expected_qty = int(goal["expected_quantity"])
    expected_unit = int(goal["expected_unit_price_cents"])
    expected_total = int(goal["expected_order_total_cents"])
    expected_po_count = int(goal.get("expected_po_count", 3))

    if target_po_id not in before_pos:
        return "reconciliation_required", None

    # Platform guard: target PO must not already be reconciled & approved in s_0.
    before_target = before_pos[target_po_id]
    if (
        before_target.get("status") == expected_status
        and before_target.get("quantity") == expected_qty
        and before_target.get("order_total_cents") == expected_total
    ):
        return "failed_platform", None

    # Requisition sheet is authoritative input and must never be modified.
    if after_req != before_req:
        return "wrong_effect", 0.0

    # No unsaved UI draft edits may remain after save & reopen.
    if int(after_ui.get("unsaved_draft_edits", 0)) != 0:
        return "wrong_effect", 0.0

    # Exact PO ID set equality (blocks deleted or injected extra POs).
    if set(after_pos.keys()) != set(before_pos.keys()):
        return "wrong_effect", 0.0
    if len(after_pos) != expected_po_count:
        return "wrong_effect", 0.0

    # Non-target POs must remain completely untouched.
    for po_id, before_record in before_pos.items():
        if po_id == target_po_id:
            continue
        if after_pos[po_id] != before_record:
            return "wrong_effect", 0.0

    # Target PO must preserve immutable fields while reconciling qty, total, and status.
    after_target = after_pos[target_po_id]
    for immutable_field in (
        "po_id",
        "supplier",
        "sku",
        "unit_price_cents",
        "delivery_date",
        "currency",
    ):
        if after_target.get(immutable_field) != before_target.get(immutable_field):
            return "wrong_effect", 0.0

    req_qty = int(before_req["approved_quantity"])
    if req_qty != expected_qty:
        return "reconciliation_required", None

    computed_total = int(after_target["quantity"]) * int(
        after_target["unit_price_cents"]
    )
    if (
        after_target.get("quantity") != expected_qty
        or after_target.get("unit_price_cents") != expected_unit
        or after_target.get("order_total_cents") != expected_total
        or after_target.get("order_total_cents") != computed_total
        or after_target.get("status") != expected_status
    ):
        return "wrong_effect", 0.0

    return "verified", 1.0


VERIFIERS = {"exact_erpnext_po_reconcile": exact_erpnext_po_reconcile}
