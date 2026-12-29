# OpenAdapt Commons

OpenAdapt Commons is a public record of desktop and web agent runs paired with fresh-session reopen evidence and a three-way verdict (`verified`, `wrong`, or `undecided`).

## Primary contribution path (zero code)

The default unit of contribution is **a real agent run + reopen evidence + verdict**, not a hand-written Python fixture:

1. **Import a run with zero Python** using `scripts/commons_run_importer.py` (supports public benchmark trajectories such as OSWorld, `openadapt.case-card/v1` bundles from `openadapt.wrap` / `diff-card` / `/commons/case`, or live web portal reopens).
2. **Verify against a reusable declarative operation contract** (`commons/contracts/*.json` via `scripts/commons_operation_verifier.py`) covering `create_record`, `update_field`, `approve_or_transition`, `export_file`, and `send_or_submit`. Adding a new web portal (proprietary SaaS or open-source ERP) requires only a declarative `portal_maps` selector entry, not custom verifier code.
3. **Route uncertainty to Second Opinion**: any run that is `undecided` (e.g., screenshot-only without fresh-session field readback) or where the reopen check disagrees with the agent's claim exports directly to `openadapt.case-card/v1` for blind human review on [openadapt.ai/commons/second-opinion](https://openadapt.ai/commons/second-opinion).

See [`commons/contracts/supplier_invoice_draft_bill.json`](contracts/supplier_invoice_draft_bill.json) and [`commons/harnesses/cross_app_invoice_reopen/`](harnesses/cross_app_invoice_reopen/) for the cross-app reference harness (supplier invoice PDF -> live Odoo-style and ERPNext-style web portals, verified by an independent fresh session reopening the saved record with zero app-specific verifier code).

## Legacy maturity tiers (hand-written fixture PRs)

Every task carries an explicit maturity tier:

1. **Fixture tested**: checks reset and verifier logic offline; does not launch the app yet.
2. **App tested**: writes/drives a real app artifact (for example a LibreOffice Calc `.ods` workbook), saves, and verifies persisted state in a second independent process.
3. **Independently reproduced**: reproduced by a second contributor with a signed receipt.

## Directory layout

- `commons/starters/`: copy-paste `Fixture tested` starter templates:
  - [`track1a/`](starters/track1a/): open-source app task (`cu.env/1.0` + deterministic `verify.py`)
  - [`track1b/`](starters/track1b/): Bring-Your-Own-License (BYOL) task kit (synthetic `s_0`, scrubbed Layer T recording, output-file `verify.py`, zero proprietary binaries)
- `commons/fixtures/`: end-to-end verified reference fixtures checked on every PR:
  - [`track1a_calc_app_tested/`](fixtures/track1a_calc_app_tested/): `App tested` LibreOffice Calc `.ods` budget task with second-process reopen verification
  - [`track1a_sample_calc_budget/`](fixtures/track1a_sample_calc_budget/): `Fixture tested` Track 1A CSV budget ledger fixture
  - [`redteam_sample_calc_break/`](fixtures/redteam_sample_calc_break/): working `red-team` verifier-break + hardened verifier + permanent regression test
  - `funnel_metrics_sample_prs.json`: offline sample data for testing `scripts/commons_funnel_metrics.py`
- [`commons/receipts/`](receipts/): canonical Ed25519-signed public receipts and `KEYS.json` public verifying key registry.
- [`commons/raw/`](raw/README.md): plain-English task specs and synthetic example files (`spec.md`, `s_0.*`, `expected_output.*`, `wrong_output.*`). `scripts/commons_compile_raw.py` turns a raw drop into a draft task scaffold for human review and independent verification.
- [`commons/submissions/`](submissions/README.md): place new community pull requests here (`commons/submissions/<your-slug>/`).

## Verifier validation: LibreOffice Calc audit

Verifiers in OpenAdapt Commons are tested against both wrong edits (false passes) and valid alternatives (false rejections), not assumed to be correct by inspection.

In a 103-case `.ods` stress audit (`62` wrong edits and `41` valid solutions, including `4` held-out sheet layouts) of the Calc verifier:

- The offline XML verifier accepted **22/62** wrong edits (`35.5%`) and rejected **30/41** valid edits (`73.2%`).
- Adding schema-aware untouched-surface checks plus second-process reopen and 2 perturbation probes in real headless LibreOffice Calc 24.2.7.2 (`--network=none`) reduced false accepts to **0/62** and false rejects to **0/41** (`~2.47 s` per task, `$0` API cost).

Read the full breakdown, root causes, and limitations in [`CALC_VERIFIER_AUDIT.md`](CALC_VERIFIER_AUDIT.md).

Guides: [Attribution Charter](CHARTER.md), [Grade the Grader GitHub Action](GRADE_THE_GRADER.md), [project ideas for 2027](IDEAS_2027.md), and a [90-minute lab for software testing classes](LAB_PACK.md).

See the root [CONTRIBUTING.md](../CONTRIBUTING.md) for the 3-second local check command, track rules, and runners.
