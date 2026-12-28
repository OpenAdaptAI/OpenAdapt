# LibreOffice Calc Verifier Audit (`22/62 -> 0/62`)

This document records the validation and hardening of the OpenAdapt Commons LibreOffice Calc `.ods` verifier (`commons/fixtures/track1a_calc_app_tested/`). It is meant for reviewers, contributors, and research partners who want concrete evidence of how verifiers are tested against false passes and false rejections.

## Summary

A verifier that reads an `.ods` file's saved XML offline can both accept corrupted workbooks and reject valid ones.

In an expanded 103-case `.ods` stress matrix (`62` wrong edits and `41` valid solutions, including `4` held-out sheet layouts), testing the PR `#3015` verifier offline vs. inside headless LibreOffice Calc 24.2.7.2 (`--network=none`) produced the following results:

| Verifier configuration | Wrong edits accepted (false pass) | 95% Clopper-Pearson CI | Valid edits rejected (false fail) | 95% Clopper-Pearson CI | Held-out layouts (`n=8` wrong / `n=8` valid) |
|---|---|---|---|---|---|
| Offline XML verifier (`verify.py`, no LibreOffice) | **22/62** (`35.5%`) | `[23.7%, 48.7%]` | **30/41** (`73.2%`) | `[57.1%, 85.8%]` | `1/8` / `6/8` |
| Unpatched `verify.py` + LibreOffice 24.2.7.2 reopen | **22/62** (`35.5%`) | `[23.7%, 48.7%]` | **21/41** (`51.2%`) | `[35.1%, 67.1%]` | `1/8` / `6/8` |
| Schema-aware untouched-surface checks + Python XML fallback | **0/62** (`0.0%`) | `[0.0%, 5.8%]` | **6/41** (`14.6%`) | `[5.6%, 29.2%]` | `0/8` / `0/8` |
| **Schema-aware checks + LibreOffice 24.2.7.2 reopen + 2 perturbation probes** | **0/62** (`0.0%`) | `[0.0%, 5.8%]` | **0/41** (`0.0%`) | `[0.0%, 8.6%]` | **`0/8` / `0/8`** |

All numbers above use the semantic-equivalence oracle (accepting valid ODF 1.2 `SUM` equivalents that recalculate to the exact total in LibreOffice Calc). Under a strict single-range `SUM(C2:C4)` syntax rule, `22/84` equivalent formulas are classified as wrong. Whether equivalent formulas are allowed is a task-specification decision that requires human review, not an automatic default.

## Round 1: Syntax and Structure Hardening (Merged in PR `#3015`)

The initial Calc verifier (`exact_ods_reconcile`) checked the target row, the `Total` row's numeric value, and whether the formula string contained `SUM(`. Independent adversarial testing exposed three false passes, all closed and merged in [PR `#3015`](https://github.com/OpenAdaptAI/OpenAdapt/pull/3015):

1. **Duplicate row-key shadowing:** Appending a second `Cloud Storage` row overwrote the first entry in a Python dictionary keyed by item name, letting a corrupted row pass.
2. **Formula substring spoofing:** Formulas such as `=SUM(0)+820` or `=IF(TRUE();820;SUM(C2:C4))` matched a naive `SUM(` check while hardcoding the total.
3. **Hidden extra columns and sheets:** Adding columns past `A:C` or inserting extra sheets went unchecked.

## Round 2: Expanded 103-Case Stress Matrix and Real LibreOffice Recalculation

To test what remained after manual hardening in PR `#3015`, we ran a 103-case `.ods` stress matrix (`62` wrong edits, `41` valid edits) spanning 10 equivalent or cache-edge formulas, 6 no-op controls, 27 subtle collateral edits, 24 plausible-but-wrong totals, and 16 held-out layout cases (6-row sheet, reordered `Category | Amount | Item` columns, USD currency cells, and row-3 offset headers with a title banner).

Each workbook was evaluated both offline (XML reader only) and through headless LibreOffice Calc 24.2.7.2 inside an offline container (`--network=none`, isolated user profile per process).

### Five untouched-surface bypasses missed by the hand-hardened verifier

Even with LibreOffice reopen enabled, the PR `#3015` verifier accepted `22/62` wrong edits across five untouched surfaces:

1. **Altered `Total` row category (`6/6` accepted):** `Total` starts with category `"Summary"`, but the untouched-row loop skipped `"Total"` and checked only its formula and amount.
2. **Overwritten or erased header row `A1:C1` (`6/6` accepted):** The parser skipped row 1 entirely.
3. **Renamed worksheet (`3/3` accepted):** The parser read sheet 0 without recording or comparing `table:name`.
4. **Swapped non-target rows (`3/3` accepted):** Keying rows by item name ignored row order between `Office Supplies` and `Bandwidth`.
5. **Unauthorized formula on the target cell (`3/3` accepted):** The verifier checked `Cloud Storage`'s category and numeric value, but did not check that `C4` remained a plain number rather than a formula (`of:=450`).

Adding schema-aware checks over the full sheet (sheet name, header row, row order, target cell formula absence, and `Total` category) eliminated all `22/62` false accepts.

### Four cases where offline XML disagrees with real LibreOffice Calc

Running the same workbooks through real headless LibreOffice Calc 24.2.7.2 exposed four cases where reading saved `.ods` XML offline gives the wrong answer:

1. **Reversed range `of:=SUM([.C4:.C2])` (`3` cases):** Offline XML parsing rejected it; LibreOffice normalized it to `of:=SUM([.C2:.C4])` and computed the exact total.
2. **Stale cached float on a live `SUM` formula (`3` cases):** Offline XML rejected a workbook whose live `SUM` formula was intact because the cached XML float was stale; LibreOffice recalculated `670 -> 820` on open.
3. **Omitted cached `office:value` on a live `SUM` formula (`3` cases):** Offline XML flagged the row as malformed; LibreOffice recalculated the exact value.
4. **Circular formula `of:=SUM([.C2:.C5])-[.C5]` with a spoofed cached total (`3` cases):** Offline XML saw the spoofed cached number; real LibreOffice evaluated the formula to `Err:522`, proving it is invalid.

To verify that a formula is live rather than hardcoded without relying on fragile syntax regexes, the hardened prototype runs two metamorphic perturbation probes in real LibreOffice (perturbing a non-target input cell, reopening in a second process, and confirming the `Total` cell shifts by the exact delta). That reduced false rejects from `30/41` (offline XML) and `6/41` (schema-aware Python fallback) to `0/41`.

### What runs in this repository

`commons/fixtures/track1a_calc_app_tested/` checks all five untouched surfaces, plus formulas in columns A and B. `WRONG_ACTIONS` in `fixture.py` plants six states, at least one per surface, each on top of a correct solution. The gate runs them on every pull request. On December 28, 2026 the earlier `verify.py` accepted all six and the current one rejects all six, both with the Python XML reader and with LibreOffice 7.4.7.2 in Docker. Both accept the correct solution.

The two perturbation probes are not in this repository, and neither is the 103-case matrix. Without LibreOffice the gate still uses the Python XML reader, so the offline false rejections described above remain. Each result names its reader in `execution_backend`.

## Measured Execution Cost and Operational Findings

Measured on Apple Silicon macOS with local Docker (`--network=none`, 4 workers, LibreOffice 24.2.7.2):

- **Single headless LibreOffice recalculation:** `824.5 ms` mean, `793.9 ms` median, `1,128.2 ms` p95.
- **Full hardened Calc verification (1 reopen + 2 perturbation probes):** `~2.47 s` per task, zero network calls, `$0` API cost.
- **Transient headless process failure:** Under 4-way Docker concurrency, `1` of `209` headless `soffice` invocations in Batch 1 exited without writing an output file (`96/96` succeeded in Batch 2; combined `304/305 = 99.67%`). Production runners must retry transient `soffice` exits and report unrecovered exits as platform failures rather than task failures.
- **Namespace preservation during XML perturbation:** Editing `.ods` XML with Python's stdlib `xml.etree.ElementTree` strips the `xmlns:of` declaration when it appears only inside `table:formula="of:=..."` attributes, causing LibreOffice 24.2 to raise `Err:510`. Preserving XML namespaces with `lxml.etree` resolved this cleanly.

## What This Means for Commons Contributors

1. **Every verifier is treated as code under test, not trusted ground truth.** Adding a new task requires planted wrong-state controls, and the [Red-Team track](../CONTRIBUTING.md#red-team-red-team-verifier-break-track-builders-vs-breakers) exists specifically to find and close bypasses like the ones above.
2. **Offline file checks are only tier 1 (`Fixture tested`).** Moving a task to `App tested` requires opening and saving the artifact in the real application and verifying the persisted state in a second independent process.
3. **Human review remains required.** Automated scripts can help scaffold a task or run mutation checks, but a person still reviews the task specification, verifies ambiguous cases (such as equivalent formula policy), and approves the verifier before merge.
