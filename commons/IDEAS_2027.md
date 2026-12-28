# Google Summer of Code 2027: project ideas

**Status:** OpenAdapt is preparing to apply to Google Summer of Code (GSoC) 2027 and has not been accepted.

Google chooses the participating organizations each year. Check the [GSoC site](https://summerofcode.withgoogle.com/) for the current list before you apply. You can work on any of these projects without GSoC.

## Before you apply

**Merge at least one CI-verified receipt first.** We do not consider a proposal from anyone without one. Any [`good first issue`](https://github.com/OpenAdaptAI/OpenAdapt/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) can earn it. The [charter](CHARTER.md) explains what a receipt is.

In your proposal, link the merged pull request, name the project, list what you will deliver every two weeks, and say how you will test it.

## Projects

### 1. Task packs for LibreOffice, GIMP, and Inkscape

Build a set of `App tested` tasks. Each one opens a synthetic file in the real app, saves it, reopens it in a second process, and verifies the result.

- **Deliver:** 10 tasks across at least two apps, each with three planted mistakes.
- **Skills:** Python, one of the three apps, file formats such as ODS, PNG, or SVG.
- **Size:** 350 hours. **Difficulty:** medium.
- **Start with:** [#3000](https://github.com/OpenAdaptAI/OpenAdapt/issues/3000), [#3003](https://github.com/OpenAdaptAI/OpenAdapt/issues/3003), [#3004](https://github.com/OpenAdaptAI/OpenAdapt/issues/3004), or [#3005](https://github.com/OpenAdaptAI/OpenAdapt/issues/3005).

### 2. Workflow verifiers for Odoo and ERPNext

Write verifiers for business records such as invoices and purchase orders. Each verifier reopens the saved record and checks that the right fields changed and nothing else did.

- **Deliver:** a local test setup for each app with synthetic data, and three verified workflows per app.
- **Skills:** Python, Docker, basic accounting or purchasing workflows.
- **Size:** 350 hours. **Difficulty:** hard.
- **Start with:** [#3006](https://github.com/OpenAdaptAI/OpenAdapt/issues/3006) or [#3008](https://github.com/OpenAdaptAI/OpenAdapt/issues/3008).

### 3. Metamorphic verifier suite

Write reusable tests that change a valid output in ways that should not affect the result, then confirm that the verifier still accepts it. Cover row order, number formats, currencies, and different starting values.

- **Deliver:** a small library that any Track 1A task can use, applied to every task already in `commons/`.
- **Skills:** Python, property-based testing.
- **Size:** 175 hours. **Difficulty:** medium.
- **Start with:** [#3009](https://github.com/OpenAdaptAI/OpenAdapt/issues/3009) or the [90-minute lab](LAB_PACK.md).

### 4. `seal-view` tooling

`seal-view` turns the signed record of a run into one HTML page that works offline. Improve the page layout and add a way to compare two runs. The code is in [`openadapt/seal_view/`](../openadapt/seal_view/).

- **Deliver:** a side-by-side view of two runs, keyboard and screen reader support, and tests that a changed record is shown as invalid.
- **Skills:** Python, HTML, JavaScript, accessibility.
- **Size:** 175 hours. **Difficulty:** medium.
- **Start with:** any `good first issue` for your receipt, then run `openadapt seal view --help`.

### 5. No-code task scaffold helper

`scripts/commons_compile_raw.py` turns a plain-English spec and synthetic example files into a draft task scaffold that a contributor and maintainer review before merge. Its offline mode reads CSV and JSON. Add support for spreadsheet files and improve the error messages.

- **Deliver:** offline scaffold support for ODS and XLSX, error messages that name the line to fix, and five human-reviewed example packs.
- **Skills:** Python, parsing, technical writing.
- **Size:** 175 hours. **Difficulty:** medium.
- **Start with:** [#3011](https://github.com/OpenAdaptAI/OpenAdapt/issues/3011) and the [raw pack guide](raw/README.md).

## Questions

Ask in [GitHub Discussions](https://github.com/OpenAdaptAI/OpenAdapt/discussions) or [Discord](https://discord.gg/yF527cQbDG).
