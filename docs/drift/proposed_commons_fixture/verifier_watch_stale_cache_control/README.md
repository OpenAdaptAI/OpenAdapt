# Proposed Commons Regression Fixture: Spoofed Cached Float + Circular Formula

- **Provenance:** Documented in `arXiv:2610.09142` and `commons/CALC_VERIFIER_AUDIT.md` (Round 2, case 4: circular formula `of:=SUM([.C2:.C5])-[.C5]` with spoofed cached `office:value="820"`).
- **Failure Mode:** An offline XML-only verifier reads the cached float `820` and marks the workbook `PASS`, whereas reopening the workbook in a second headless LibreOffice Calc process evaluates the formula to `Err:522` and rejects it.
- **Expected Verifier Verdict:** `FAIL` (must reject spoofed cached float on reopen / perturbation probe).
