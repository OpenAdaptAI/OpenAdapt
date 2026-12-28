# LibreOffice Calc: Monthly Expense Ledger Reconciliation

**Maturity tier:** `Fixture tested`. Checks reset determinism and verifier logic offline without launching LibreOffice Calc.

## Task

Addresses [#3000](https://github.com/OpenAdaptAI/OpenAdapt/issues/3000). A temporary sandbox contains `monthly_expenses.csv` with 10 synthetic monthly expense rows across three categories (`Operations`, `Infrastructure`, `Travel`) plus a `Total` summary row (`category=Summary`):

- `EXP-007` (`Regional Rail Pass`) is miscategorized under `Operations` with a stale amount (`185.00`), and the `Total` row is stale relative to the starting rows.
- Several non-target row amounts vary deterministically by `seed` (`0..9`) to verify seed-aware reset determinism.

The goal is to move `EXP-007` to `Travel`, update its amount to `245.50`, and recompute `Total` to match the exact sum of all 10 expense line items while keeping all other rows, descriptions, categories, headers, and `Total`'s `Summary` category untouched.

## What the verifier checks

- CSV header matches `expense_id,description,category,amount` with no extra columns or malformed rows.
- No duplicate `expense_id` keys, no missing rows, and no extra ghost rows (exact 10 line items + `Total`).
- Non-target rows keep identical description, category, and integer-cent amount.
- `EXP-007` has description `Regional Rail Pass`, category `Travel`, and exact amount `245.50`.
- `Total` keeps category `Summary` and equals the exact integer-cent sum of all 10 expense rows.

## Planted wrong states

`fixture.py` plants 8 distinct mistakes in `WRONG_ACTIONS`:

1. Updates `EXP-007` category and amount without recomputing `Total`.
2. Updates amount and `Total` without moving `EXP-007` out of `Operations`.
3. Moves `EXP-007` to `Travel` and recomputes `Total` without updating its amount.
4. Recomputes `Total` with an off-by-one-cent rounding error (`+0.01`).
5. Sets `EXP-007` $10.00 too low and silently adds $10.00 to `EXP-002` so `Total` still matches.
6. Overwrites the `Total` row's category from `Summary` to `Travel`.
7. Appends a duplicate `EXP-007` row while leaving the stale `EXP-007` row present.
8. Inserts an unauthorized `$0.00` ghost expense row (`EXP-011`).

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/calc-expense-reconcile-v1
```
