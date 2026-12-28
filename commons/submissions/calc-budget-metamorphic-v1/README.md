# LibreOffice Calc: Metamorphic Budget Verifier Suite

**Maturity tier:** `Fixture tested`. Checks reset determinism, metamorphic invariance, and planted wrong-state rejection offline without launching LibreOffice.

## Purpose

Addresses [#3009](https://github.com/OpenAdaptAI/OpenAdapt/issues/3009): hardens a Commons budget reconciliation verifier so equivalent valid outputs pass under controlled transformations while subtle mistakes still fail across all 10 seeds (`0..9`).

## Task

Each seed creates a sandboxed workspace containing:

- `budget.csv`: 4 synthetic line items (`Office Supplies`, `Bandwidth`, `Monitoring`, `Cloud Storage`) plus 4 summary rows (`Subtotal`, `Discount`, `Tax`, `Total`), formatted as currency strings.
- `assumptions.json`: deterministic per-seed `target_amount_cents`, `discount_bps`, and `tax_bps` so no single hardcoded constant can pass across seeds.

The goal is to move `Cloud Storage` to `Operations` at the seed's target amount, keep all other line items unchanged in value and category, and recompute `Subtotal`, `Discount`, `Tax`, and `Total` using exact half-up integer-cent arithmetic.

## Metamorphic Invariance Axes (10/10 seeds)

1. **Row order invariance:** Arbitrary permutations of line-item rows (and summary row ordering) pass verification when categories, values, and summary figures match.
2. **Locale and currency format invariance:** Equivalent US (`$1,250.50`, `1,250.50`, `USD 1,250.50`, ` 1,250.50 `) and EU (`1.250,50 EUR`, `€1.250,50`, `1.250,50`, `1 250,50 EUR`) amount formats parse to identical integer cents via `parse_cents()`.
3. **Assumption perturbations across 10 seeds:** Starting amounts, tax rates (`5%`–`12%`), discount rates (`0%`–`5%`), and target amounts vary deterministically across seeds `0..9`.

## Planted Subtle Wrong States (all rejected across 10 seeds)

`fixture.py` plants 8 distinct wrong states in `WRONG_ACTIONS`:

1. Off-by-one-cent rounding error (`+0.01` drift on `Total`).
2. Compensating non-target row edit (shifts `$5.00` from `Cloud Storage` to `Bandwidth` so `Subtotal`, `Discount`, `Tax`, and `Total` still match).
3. Locale separator drop (`100x` magnitude corruption when decimal separator is lost).
4. Mixed/corrupted locale separator (`1.25050` / `1,250,50` syntax rejected by `parse_cents`).
5. Stale summary rows (target updated without recomputing `Total`).
6. Altered `Total` row category (`Summary` changed to `Operations`).
7. Extra zero-amount ghost line item inserted into the table.
8. Tampered `assumptions.json` (lowering `tax_bps` to fake a smaller total).

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/calc-budget-metamorphic-v1
uv run --no-project commons/submissions/calc-budget-metamorphic-v1/metamorphic_check.py
pytest -q tests/test_commons_metamorphic.py
```
