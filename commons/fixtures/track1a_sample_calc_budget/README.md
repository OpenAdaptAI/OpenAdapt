# Track 1A Reference Fixture: LibreOffice Calc Monthly Budget Reconciliation

Working end-to-end Track 1A (`cu.env/1.0`) fixture with:
- Isolated `TemporaryDirectory` resettable synthetic ledger (`budget.csv`) across 10 seeds
- Deterministic `verify.py` checking the updated line item, category, and recomputed sum
- Planted wrong action (`WRONG_ACTION`) that updates a row without recomputing `Total`
- Signed `cu/1.0` demonstration bundle in `bundle/` verified by `scripts/commons_ci_gate.py`

Run locally:

```bash
python3 scripts/commons_ci_gate.py --submission commons/fixtures/track1a_sample_calc_budget
```
