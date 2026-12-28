# Red-Team Verifier Break: Calc `.ods` Untouched-Surface Bypasses

**Track:** `red-team` (`false_pass`)  
**Target task:** [`commons/fixtures/track1a_calc_app_tested`](../../fixtures/track1a_calc_app_tested/)  
**Maturity tier:** `Fixture tested`

## Vulnerability Demonstrated (Against Live `main`)

Unlike the synthetic `redteam_sample_calc_break` fixture (which defines a local `UNHARDENED_VERIFIER`), `attack.py` intentionally omits `UNHARDENED_VERIFIER` so `scripts/commons_ci_gate.py` attacks the live `exact_ods_reconcile` verifier in `commons/fixtures/track1a_calc_app_tested/verify.py`.

Three untouched-surface bypasses slip past the live `exact_ods_reconcile` verifier on `main` (matching the surface gaps documented in [`commons/CALC_VERIFIER_AUDIT.md`](../../CALC_VERIFIER_AUDIT.md)):

1. **Altered `Total` row category (`B5`):** The untouched-row loop skips `"Total"`, so overwriting `"Summary"` with `"Operations"` or `""` (e.g., via an accidental drag-fill down column B in Calc) returns `("verified", 1.0)`.
2. **Unauthorized formula on the target cell (`C4`):** The verifier checks `Cloud Storage`'s category and numeric value, but does not verify that `formula` remains `None`, so writing `of:=450` instead of a plain numeric literal returns `("verified", 1.0)`.
3. **Swapped non-target row order:** Comparing rows solely by dictionary key ignores `row_numbers`, so swapping `Office Supplies` (row 2) and `Bandwidth` (row 3) returns `("verified", 1.0)`.

## Fix (`hardened_verify.py` & `regression_test.py`)

`hardened_verify.py` keeps all existing `track1a_calc_app_tested` checks (layout flags, full-range `SUM`, key-set equality, untouched non-target rows, exact total) and adds:

- Strict `Total` category immutability (`after["Total"]["category"] == before["Total"]["category"]`).
- Target-cell formula immutability (`after[target_item].get("formula") == before[target_item].get("formula")`).
- Non-target row-order invariance check via `__meta__.row_numbers` when present.

`regression_test.py` verifies each bypass class individually across seeds `0..2`, proving that the live unhardened verifier accepts them and the hardened verifier rejects them while preserving 10 clean resets.

## Run

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/redteam-calc-ods-surface-bypass-v1
```
