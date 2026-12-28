# Track 1A App Tested Fixture: LibreOffice Calc `.ods` Budget Reconciliation

**Maturity tier:** `App tested`

This fixture writes a real OpenDocument Spreadsheet (`budget.ods` ZIP/XML archive with an ODF `of:=SUM([.C2:.C4])` formula), updates `Cloud Storage` to `450.00` in `Operations`, saves the workbook, and reopens it in a second independent process to verify both persisted numeric values and the `SUM` formula.

The verifier also rejects edits nobody asked for: a changed `Total` category, header row, sheet name, or row order, or a formula in the target cell. `WRONG_ACTIONS` in `fixture.py` plants each one.

## Run with the App Tested runner

```bash
uv run scripts/commons_run.py commons/fixtures/track1a_calc_app_tested
```

When `soffice` (`libreoffice`) is installed on `PATH`, the runner uses two separate headless LibreOffice processes (with isolated `-env:UserInstallation` profiles) to save/recalculate and reopen the `.ods` file. On machines without LibreOffice installed, it still builds the real `.ods` archive and reopens it in a second independent Python subprocess, printing install instructions for full `soffice` recalculation.

## Run through the CI gate

```bash
uv run scripts/commons_ci_gate.py --submission commons/fixtures/track1a_calc_app_tested
```

For the 103-case verifier audit (`22/62 -> 0/62` false accepts and `30/41 -> 0/41` false rejects with real LibreOffice 24.2.7.2 recalculation), see [`commons/CALC_VERIFIER_AUDIT.md`](../../CALC_VERIFIER_AUDIT.md).
