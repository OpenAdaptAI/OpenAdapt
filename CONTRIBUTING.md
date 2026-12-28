# Contributing to OpenAdapt & OpenAdapt Commons

Thank you for contributing to OpenAdapt! Participation in this project is governed by the [Code of Conduct](CODE_OF_CONDUCT.md). OpenAdapt collects zero local CLI telemetry.

## Quick start (OpenAdapt Commons)

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/OpenAdaptAI/OpenAdapt?quickstart=1)

Open a ready-made environment in your browser with the button above, or run the Commons CI gate on your computer. You need Git and [`uv`](https://docs.astral.sh/uv/). This sparse checkout is about 6.8 MB and leaves out the rest of the monorepo:

```bash
git clone --depth 1 --filter=blob:none --sparse https://github.com/OpenAdaptAI/OpenAdapt.git
cd OpenAdapt && git sparse-checkout set commons scripts
uv run scripts/commons_ci_gate.py --all commons/fixtures --all commons/starters
```

Expected output:

```text
PASS [track red-team | Fixture tested] commons/fixtures/redteam_sample_calc_break (task_id=redteam-calc-non-target-tamper-v1)
PASS [track 1a | App tested] commons/fixtures/track1a_calc_app_tested (task_id=track1a-calc-ods-reconcile-v1)
PASS [track 1a | Fixture tested] commons/fixtures/track1a_sample_calc_budget (task_id=track1a-calc-budget-reconcile-v1)
PASS [track 1a | Fixture tested] commons/starters/track1a (task_id=starter-track1a-vscode-settings-v1)
PASS [track 1b | Fixture tested] commons/starters/track1b (task_id=starter-track1b-excel-expense-summary-v1)
```

Verify the signed public receipts in `commons/receipts/` as well:

```bash
uv run scripts/commons_ci_gate.py --all commons/fixtures --all commons/starters --verify-receipts commons/receipts
```

To open a pull request, fork the repository on GitHub and use your fork's URL in the `git clone` command.

More Commons guides:

- [Attribution Charter](commons/CHARTER.md): how merged work earns credit
- [Project ideas for 2027](commons/IDEAS_2027.md): longer projects, including for people who plan to apply to Google Summer of Code
- [90-minute lab](commons/LAB_PACK.md): a verifier-testing exercise for university classes

## Task maturity tiers

Every Commons task states its maturity tier explicitly:

1. **Fixture tested** (`maturity: fixture_tested`): checks reset and verifier logic offline; does not launch the app yet. The starter CSV/JSON templates under `commons/starters/` are `Fixture tested`.
2. **App tested** (`maturity: app_tested`): drives a real app or document archive (such as LibreOffice Calc `.ods`), saves the file, and reopens it in a second independent process to verify persisted values and formulas. `act()` must report what it ran on, for example `info["backend"] = "libreoffice"`, or the tier drops to `Fixture tested`. Trivial in-memory stubs are flagged in `Fixture tested` output and blocked from `App tested`.
3. **Independently reproduced** (`maturity: independently_reproduced`): verified by a second contributor with a signed receipt in `commons/receipts/`.

Run the `App tested` LibreOffice Calc runner locally:

```bash
uv run scripts/commons_run.py commons/fixtures/track1a_calc_app_tested
```

## Reproduction Swaps

In a swap, two contributors each run the other's merged task on their own computer. If it works, the task moves up to `Independently reproduced`, and the person who reproduced it earns a signed receipt.

Both tasks must be merged and `App tested`. The gate does not let a `Fixture tested` stub move up.

1. **Find a partner.** Comment on their merged pull request, or ask in [Discord](https://discord.gg/yF527cQbDG).
2. **Run their task** from a fresh checkout of `main`, on a computer they have not used:

   ```bash
   git rev-parse HEAD
   uv run scripts/commons_ci_gate.py --submission commons/submissions/<partner-slug>
   ```

3. **If it fails,** open an issue with the output. A failure you can explain is useful, and it can become a [Red-Team](#red-team-red-team-verifier-break-track-builders-vs-breakers) submission.
4. **If it passes,** open a pull request that changes two lines in their `env.yaml`:

   ```yaml
   maturity: independently_reproduced
   independent_reproductions: 1
   ```

   If the task already has reproductions, add 1 to the number. In the pull request, link the original one and include the commit from step 2, the gate output, your operating system, and the app version.
5. **Your partner does the same** with your task.

The gate fails until your signed receipt is there, because the number in `env.yaml` proves nothing by itself. Before merging, a maintainer signs the receipt and adds it to your pull request under `commons/receipts/`. The original author needs a receipt too, since the earliest one names the author. Don't sign it yourself or edit `KEYS.json`. The same person can't be both author and reproducer.

## Pick a Commons track

Every Commons submission lives in its own folder under `commons/submissions/<your-slug>/` and must pass `scripts/commons_ci_gate.py` before merge. Open an issue from the templates in [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/) (including the No-Code Task Spec form if you prefer not to write Python) or open a pull request directly with [`.github/PULL_REQUEST_TEMPLATE/commons_submission.md`](.github/PULL_REQUEST_TEMPLATE/commons_submission.md).

### Track 1A: Open-source app task (`cu.env/1.0` + `verify.py`)

Target apps: **LibreOffice Calc, LibreOffice Writer, GIMP, Inkscape, VS Code, Thunderbird, Odoo Community, ERPNext**.
Starter template (`Fixture tested`): [`commons/starters/track1a/`](commons/starters/track1a/) · `App tested` reference: [`commons/fixtures/track1a_calc_app_tested/`](commons/fixtures/track1a_calc_app_tested/) · `Fixture tested` CSV reference: [`commons/fixtures/track1a_sample_calc_budget/`](commons/fixtures/track1a_sample_calc_budget/).

Copy-paste `env.yaml`:

```yaml
format: cu.env/1.0
id: my-calc-task-v1
track: "1a"
app: libreoffice-calc
maturity: fixture_tested
instruction: Reconcile budget.csv and update Total to match the exact sum.
target: my_target
verifier: my_verifier
seeds: [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]
max_steps: 1
goal:
  expected_total: 45000
```

Requirements checked by CI:
- `fixture.py` exposes `TARGETS`, baseline `policy(obs, info)`, and `WRONG_ACTION` (or `WRONG_ACTIONS` / `plant_wrong_state(target)`).
- `verify.py` exposes `VERIFIERS` and checks persisted state independently of agent output.
- `verify.py` uses no mocks. The gate rejects `unittest.mock`, `MagicMock`, and `monkeypatch` in every track's verifier, including `hardened_verify.py`.
- Passes **repeated-seed determinism** (resets the same seed twice after policy mutation and compares starting state hashes) plus **10 consecutive clean resets** and **rejects planted wrong states** (plus unmodified `s_0`). At least one planted action must save a state that differs from `s_0`.
- Any optional `bundle/` directory passes canonical manifest, SHA-256 inventory, Ed25519 signature, and `manifest.json` `task_id` checks matching `env.yaml` `id` or folder slug.

### Track 1B: Bring-Your-Own-License (BYOL) task kit

Target apps you already own locally: **Microsoft Excel, Microsoft Word, Microsoft PowerPoint, Adobe Photoshop**.
Starter template (`Fixture tested`): [`commons/starters/track1b/`](commons/starters/track1b/).

Copy-paste `byol_task.yaml`:

```yaml
format: cu.byol/1.0
id: my-excel-byol-task-v1
track: "1b"
app: microsoft-excel
maturity: fixture_tested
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
- Passes **10 consecutive clean sandbox resets** of `s_0` and **rejects 1 planted wrong output** (plus unmodified `s_0`). The wrong output cannot be a copy of `s_0`.

### Red-Team (`red-team`): Verifier-Break Track (Builders vs. Breakers)

Found a way to fool an existing verifier (`false_pass`) or a valid solution that an existing verifier rejects (`false_fail`)? Submit a verifier break under `commons/submissions/<your-break-slug>/`.
Working reference: [`commons/fixtures/redteam_sample_calc_break/`](commons/fixtures/redteam_sample_calc_break/).

Required files:
- `redteam.yaml` (`format: cu.redteam/1.0`, `track: "red-team"`, `target_task`, `attack_kind: false_pass | false_fail`)
- `attack.py` (`ATTACK_ACTION` or `build_attack_state(before, goal)` proving the break against the unhardened verifier)
- `hardened_verify.py` (patched verifier registering `VERIFIERS[...]`)
- `regression_test.py` (`run_regression(target_env, hardened_verifier)` or `test_*()` assertions)

CI proves that the attack breaks the unhardened verifier, is fixed by `hardened_verify.py`, preserves 10 clean resets and wrong-state rejection, and passes `regression_test.py`.

### No-code task drops (`commons/raw/`)

If you know the workflow but prefer not to write Python, submit a synthetic raw pack (`spec.md`, `s_0.*`, `expected_output.*`, `wrong_output.*`) via the **Commons No-Code Task Spec** issue template or under `commons/raw/<slug>/`. See [`commons/raw/README.md`](commons/raw/README.md) and `scripts/commons_compile_raw.py` to generate a draft task scaffold with a `Co-authored-by:` credit trailer for human review and independent verification before merge.

### Frontier-gap scoring (`scripts/commons_frontier_score.py`)

Score an `App tested` task against a stock open-weights VLM (`Qwen/Qwen2.5-VL-7B-Instruct` over an OpenAI-compatible local vLLM/Ollama endpoint) across 10 seeds to measure whether `stock_vlm <= 2/10` while `human_verifier == 10/10`:

```bash
uv run scripts/commons_frontier_score.py commons/fixtures/track1a_calc_app_tested \
  --endpoint http://localhost:8000/v1/chat/completions
```

## Local verification before opening a PR

```bash
uv run scripts/commons_ci_gate.py --submission commons/submissions/<slug>
ruff check commons/submissions/<slug>
```

If you are editing repository scripts or tests, run the Commons pytest suite too. A sparse checkout needs the full file tree first (`git sparse-checkout disable`):

```bash
pytest -q tests/test_commons_funnel.py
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
