# Contributing to OpenAdapt & OpenAdapt Commons

Thank you for contributing to OpenAdapt! Participation in this project is governed by the [Code of Conduct](CODE_OF_CONDUCT.md). OpenAdapt collects zero local CLI telemetry.

## Quick start (OpenAdapt Commons)

```bash
git clone https://github.com/OpenAdaptAI/OpenAdapt.git
cd OpenAdapt
python3 -m pip install -e ".[dev]"
```

Verify the offline Commons CI gate locally:

```bash
python3 scripts/commons_ci_gate.py --all commons/fixtures --all commons/starters
```

## Pick a Commons track

Every Commons submission lives in its own folder under `commons/submissions/<your-slug>/` and must pass `scripts/commons_ci_gate.py` before merge. Open an issue from one of the 12 `good-first-task` templates in [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/) or open a pull request directly with [`.github/PULL_REQUEST_TEMPLATE/commons_submission.md`](.github/PULL_REQUEST_TEMPLATE/commons_submission.md).

### Track 1A: Open-source app task (`cu.env/1.0` + `verify.py`)

Target apps: **LibreOffice Calc, LibreOffice Writer, GIMP, Inkscape, VS Code, Thunderbird, Odoo Community, ERPNext**.
Starter template: [`commons/starters/track1a/`](commons/starters/track1a/) · Reference fixture: [`commons/fixtures/track1a_sample_calc_budget/`](commons/fixtures/track1a_sample_calc_budget/).

Copy-paste `env.yaml`:

```yaml
format: cu.env/1.0
id: my-calc-task-v1
track: "1a"
app: libreoffice-calc
instruction: Reconcile budget.csv and update Total to match the exact sum.
target: my_target
verifier: my_verifier
seeds: [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]
max_steps: 1
goal:
  expected_total: 45000
```

Requirements checked by CI:
- `fixture.py` exposes `TARGETS`, baseline `policy(obs, info)`, and `WRONG_ACTION` (or `plant_wrong_state(target)`).
- `verify.py` exposes `VERIFIERS` and checks state independently of agent output.
- Passes **10 consecutive clean resets** with zero cross-reset state leaks and **rejects 1 planted wrong state** (plus unmodified `s_0`).
- Any optional `bundle/` directory passes canonical manifest, SHA-256 inventory, and Ed25519 signature checks in `scripts/commons_ci_gate.py`.

### Track 1B: Bring-Your-Own-License (BYOL) task kit

Target apps you already own locally: **Microsoft Excel, Microsoft Word, Microsoft PowerPoint, Adobe Photoshop**.
Starter template: [`commons/starters/track1b/`](commons/starters/track1b/).

Copy-paste `byol_task.yaml`:

```yaml
format: cu.byol/1.0
id: my-excel-byol-task-v1
track: "1b"
app: microsoft-excel
license_model: byol
synthetic_only: true
instruction: Update Cloud Hosting to 420 and recalculate Total to 1120.
starting_file: s_0.csv
expected_output_file: expected_output.csv
wrong_output_file: wrong_output.csv
layer_t_recording: recording_layer_t.json
verifier: csv_total_exact
goal:
  target_item: Cloud Hosting
  target_amount: 420
  expected_total: 1120
```

Requirements checked by CI:
- **Synthetic files only:** `s_0`, outputs, and scrubbed Layer T recording (`cu.layer_t/1.0` JSON or signed `cu/1.0` bundle) contain zero PII and zero employer or customer data.
- **Zero proprietary binaries:** `.exe`, `.msi`, `.dmg`, `.pkg`, `.app`, `.dll`, `.so`, `.dylib`, and installers are rejected automatically.
- Passes **10 consecutive clean sandbox resets** of `s_0` and **rejects 1 planted wrong output** (plus unmodified `s_0`).

## Local verification before opening a PR

```bash
python3 scripts/commons_ci_gate.py --submission commons/submissions/<your-slug>
pytest -q tests/test_commons_funnel.py
ruff check openadapt scripts/commons_ci_gate.py scripts/commons_funnel_metrics.py tests/test_commons_funnel.py
```

Batch your fixes into one push rather than pushing per edit. Every push to a pull request starts a new CI run and cancels the run in progress.

## Monorepo packages and code contributions

`OpenAdaptAI/OpenAdapt` is a monorepo:
- **Root (`openadapt/`, `tests/`)**: launcher packaging, unified CLI compatibility, and CI.
- **`packages/flow`**: compiler, replay, verification, governed repair, and backend implementation. The MCP server's code is in `openadapt_flow.agent`. New engine, replay, repair, policy, and backend work belongs in `packages/flow`.
- **`packages/types`**: shared request, result, and receipt models (`openadapt-types`). Depends only on Pydantic and never imports Flow.
- **`packages/agent`**: the `openadapt-agent` package on top of `openadapt_flow.agent`.
- **`packages/capture`, `packages/privacy`, `packages/desktop`, `packages/tray`**: each keeps its own README, tests, and lockfile.

See [`.github/workflows/packages.yml`](.github/workflows/packages.yml) for per-package install and test commands, and the [signed Production record](https://docs.openadapt.ai/production-lifecycle.json) for the current admission state.

Capability changes document themselves in the same pull request under `capabilities/` (one file per row of [CAPABILITIES.md](CAPABILITIES.md)). Do not hand-edit `CAPABILITIES.md` or `llms-full.txt`; CI rejects manual edits and regenerates them after merge.

## Licensing and the open-core boundary

OpenAdapt is open-core. The public repositories are **MIT licensed** (with Apache 2.0 permitted where noted for starter assets). The hosted control plane (OpenAdapt Cloud) is a proprietary commercial service, and certain customer data and tuning stay private by policy.

- Never contribute real customer or employer fixtures, production data, secrets, deployment recipes, or proprietary system identifiers tied to real deployments. CI enforces `scripts/check_source_boundary.py` using [`source-policy.public.json`](source-policy.public.json) and stops if that file is missing or incomplete. Synthetic, reproducible fixtures are welcome.
- Never copy or vendor GPL, AGPL, SSPL, or other non-MIT-compatible code into this repository or its built packages.
- The OpenAdapt name and logo are trademarks and are not covered by the MIT License; see [TRADEMARKS.md](TRADEMARKS.md).

## Developer Certificate of Origin and CLA

By submitting a contribution you certify the [Developer Certificate of Origin (DCO) 1.1](https://developercertificate.org/): that you wrote the contribution or otherwise have the right to submit it under the MIT License. Signing off your commits (`git commit -s`) is appreciated, and the certification applies to every contribution regardless.

An optional Contributor License Agreement is published at [`packages/flow/CLA.md`](packages/flow/CLA.md) (individuals) and [`packages/flow/CCLA.md`](packages/flow/CCLA.md) (companies). It is not enforced yet; until enabled, the DCO and the MIT License govern your contribution.

## Questions?

- [Discord](https://discord.gg/yF527cQbDG)
- [GitHub Discussions](https://github.com/OpenAdaptAI/OpenAdapt/discussions)
