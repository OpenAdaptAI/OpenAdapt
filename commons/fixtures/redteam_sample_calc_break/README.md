# Red-Team Fixture: Non-Target Row Siphon Break

**Track:** `red-team` (Builders vs. Breakers)
**Target task:** `commons/fixtures/track1a_sample_calc_budget`
**Attack kind:** `false_pass`

## What this proves

An unhardened budget verifier that only checks the target row (`Cloud Storage`) and the `Total` row can be fooled by an edit that shifts `50.00` from `Office Supplies` to `Bandwidth` while keeping the total sum unchanged.

This submission supplies:
- `attack.py`: reproduces the `false_pass` against `UNHARDENED_VERIFIER`.
- `hardened_verify.py`: enforces exact row-key set equality and non-target row immutability.
- `regression_test.py`: permanently checks row siphoning, injected zero-value rows, and unmodified states.

## Verify locally

```bash
uv run scripts/commons_ci_gate.py --submission commons/fixtures/redteam_sample_calc_break
```
