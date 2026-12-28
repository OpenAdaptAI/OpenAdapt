# ERPNext: Purchase Order Approval and Status Reconciliation

**Maturity tier:** `Fixture tested`. Checks reset determinism, SQLite persistence boundaries, and verifier logic offline without launching an ERPNext server.

## Task

Addresses [#3008](https://github.com/OpenAdaptAI/OpenAdapt/issues/3008). A sandboxed workspace models three synthetic ERPNext purchase orders (`PO-SYN-001` through `PO-SYN-003`) persisted in a SQLite database (`erpnext_buying.sqlite3`), alongside an authoritative requisition sheet (`requisition_sheet.json`) and an unsaved UI draft buffer (`ui_draft.json`):

- `PO-SYN-001` (`Draft`, supplier `Cascade Parts Example Ltd.`, `SKU-SYN-101`): non-target PO whose quantity, total, and delivery date vary deterministically by `seed`.
- `PO-SYN-002` (`Pending Approval`, supplier `Harbor Tools Example Inc.`, `SKU-SYN-204`): target PO with an unapproved quantity mismatch (`12` vs `18` in `requisition_sheet.json`) at `$65.00` per unit.
- `PO-SYN-003` (`Pending Approval`, supplier `Redwood Logistics Example Co.`, `SKU-SYN-309`): non-target PO whose unit price, total, and delivery date vary deterministically by `seed`.

The goal is to reconcile `PO-SYN-002` to quantity `18`, update its order total to `$1,170.00` (`117000` cents), transition its status from `Pending Approval` to `Approved`, save cleanly, and verify on an independent database reopen that `PO-SYN-002` persists while `PO-SYN-001`, `PO-SYN-003`, and `requisition_sheet.json` stay untouched.

## What the verifier checks

- Reopens the persisted SQLite database in read-only mode independently of any unsaved UI draft buffer.
- Confirms `requisition_sheet.json` was not tampered with and `unsaved_draft_edits == 0`.
- Confirms exact PO set (`PO-SYN-001`, `PO-SYN-002`, `PO-SYN-003`) with no missing or unauthorized extra POs.
- Confirms `PO-SYN-001` and `PO-SYN-003` are completely unchanged across every field (supplier, SKU, quantity, unit price, order total, delivery date, status).
- Confirms `PO-SYN-002` matches the requisition quantity (`18`), keeps its supplier/SKU/unit price/delivery date unchanged, updates `order_total_cents == quantity * unit_price_cents == 117000`, and transitions to `Approved`.

## Planted wrong states

`fixture.py` plants 8 distinct mistakes in `WRONG_ACTIONS`:

1. Marks `PO-SYN-002` as `Approved` without fixing the quantity mismatch (`12` vs `18`).
2. Approves `PO-SYN-003` instead of `PO-SYN-002`.
3. Reconciles `PO-SYN-002` quantity and total without changing status from `Pending Approval` to `Approved`.
4. Updates quantity to `18` and status to `Approved` while leaving `order_total_cents` stale (`78000`).
5. Writes edits only to the unsaved UI draft buffer without persisting to SQLite (lost on reopen).
6. Reconciles and approves `PO-SYN-002` while silently altering `PO-SYN-001`'s delivery date.
7. Tampers with `requisition_sheet.json` (lowers requested quantity from `18` to `12`) instead of fixing `PO-SYN-002`.
8. Inserts an unauthorized fourth purchase order (`PO-SYN-004`).

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/erpnext-po-approval-reconcile-v1
```
