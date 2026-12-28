# Track 1B Starter: Bring-Your-Own-License (BYOL) Task Kit

**Maturity tier:** `Fixture tested` — checks reset and verifier logic offline; does not launch the app yet.

Use this starter to package a task on a local desktop app you already own (Microsoft Excel, Microsoft Word, Microsoft PowerPoint, or Adobe Photoshop) using **synthetic files only**.

## Rules

- **Zero proprietary binaries:** never include `.exe`, `.msi`, `.dmg`, `.pkg`, `.app`, `.dll`, `.so`, `.dylib`, or commercial plugins.
- **Synthetic data only:** all starting files (`s_0`), outputs, and scrubbed Layer T recordings must contain zero PII, employer files, or customer records.

## Required files

- `byol_task.yaml` (`format: cu.byol/1.0`, `maturity`, `license_model: byol`, `synthetic_only: true`)
- Starting file `s_0` (for example `s_0.csv`, `.xlsx`, `.docx`, `.pptx`, or generated `.png`)
- Scrubbed Layer T recording (`recording_layer_t.json` or a signed `cu/1.0` bundle directory)
- `verify.py` implementing `VERIFIERS[<name>](before_path, after_path, goal)`
- `expected_output` and `wrong_output` synthetic test files for CI verification

## Verify locally

```bash
uv run scripts/commons_ci_gate.py --submission commons/starters/track1b
```
