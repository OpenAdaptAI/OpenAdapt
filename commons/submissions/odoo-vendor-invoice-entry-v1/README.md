# Odoo Community: Vendor Invoice Line-Item Entry & Post-Save Reopen Check

**Maturity tier:** `Fixture tested`. Checks reset determinism, SQLite persistence boundaries, and verifier logic offline without launching a full Odoo server.

## Task

Addresses [#3006](https://github.com/OpenAdaptAI/OpenAdapt/issues/3006). A sandboxed workspace models a draft Odoo Community vendor bill using a persisted SQLite database (`odoo_accounting.sqlite3`) plus separate UI draft/session state (`ui_session.json`, `ui_draft.json`):

- Fictional supplier: `Northwind Supplies Example Co.` (`billing@example.com`).
- Starting state (`s_0`): 2 persisted line items (`Office Ergonomic Mats` and `Bulk Thermal Labels`) and 1 missing 3rd line item. The invoice reference number (`BILL/2026/0010`–`BILL/2026/0019`) and existing line unit prices vary deterministically by `seed` (`0..9`).
- Goal state: Add `Packing Tape Cartons` (quantity `4`, unit price `22.50`, tax `10%`), save to persisted storage, close the edit form with zero validation banners, and confirm on an independent database reopen that all 3 line items plus recalculated subtotal, tax total, and grand total persist without modifying the original 2 lines or vendor metadata.

## What the verifier checks

- Reopens the persisted SQLite bill snapshot independently of any unsaved UI draft buffer.
- Confirms `form_open` is `False`, `validation_banner` is empty, and `unsaved_draft_lines == 0`.
- Confirms vendor name, vendor email, invoice reference, and bill status (`draft`) are unchanged.
- Confirms every saved line belongs to this bill, and that no other bill was added or changed.
- Confirms the original 2 line items are preserved verbatim and the exact 3rd line item (`Packing Tape Cartons`, qty `4`, unit price `2250` cents, tax `1000` bps) is persisted with no duplicates.
- Confirms exact integer-cent arithmetic (half-up rounding) for line subtotals, line taxes, bill subtotal, bill tax total, and grand total.

## Planted wrong states

`fixture.py` plants 10 distinct mistakes in `WRONG_ACTIONS`:

1. Enters the 3rd line item in the UI draft buffer without saving (lost on reopen).
2. Saves with the wrong quantity (`3` instead of `4`).
3. Saves with a missing tax rate (`0%` instead of `10%`).
4. Persists the 3rd line item without recalculating stored bill subtotal/tax/grand total.
5. Saves while leaving an unresolved validation banner and open form.
6. Silently alters the unit price on an existing line item (`Office Ergonomic Mats`).
7. Double-submits the 3rd line item (duplicate row, 4 lines instead of 3).
8. Modifies vendor metadata (invoice reference / email) while saving.
9. Saves the 3rd line item on another vendor's bill, while this bill's totals still count it.
10. Leaves an extra empty bill behind.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/odoo-vendor-invoice-entry-v1
```
