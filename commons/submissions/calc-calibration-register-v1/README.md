# LibreOffice Calc: instrument calibration register

**Maturity:** Fixture tested. The target persists real CSV files suitable for
opening in Calc. The Python fixture does not launch the Calc UI or claim an
app-tested/reproduced tier.

A synthetic engineering lab has received new instrument certificates. The
operator must reconcile two register entries against the correct, most recent
certificate for each asset and serial number, ignoring stale and future
certificates and certificates for a different serial. A guard-band rule
is given explicitly, including unit conversion and the inclusive boundary.
This is a fictional administrative workflow, not a clinical decision tool.

The seed varies serials, dates, signed errors and pass/hold outcomes. The
written state is reread from disk. The independent verifier uses exact
rational arithmetic rather than the baseline's Decimal calculations. It
compares all register rows and fields, verifies the source CSV's content and
digest, rejects unmodified or malformed output, and does not trust the
baseline's returned actions.

Planted wrong states include partial reconciliation, selecting future or
wrong-serial certificates, failing equality at the guard-band limit,
incorrect due date, unrelated changes, changing the tolerance, duplicated or
reordered records, and source evidence mutation. The tests also exercise
all ten seeds and the negative-error and HOLD cases.

All data are generated specifically for this fixture. No patient, employer,
customer, or identifiable real-world data are used.

Run from repository root:

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/calc-calibration-register-v1
ruff check commons/submissions/calc-calibration-register-v1
python commons/submissions/calc-calibration-register-v1/test_submission.py -v
```

