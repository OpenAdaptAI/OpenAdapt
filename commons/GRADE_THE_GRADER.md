# Grade the Grader: Audit Any Task Verifier in GitHub Actions

Any benchmark or AI agent repository can test its own verifiers on every pull request using the MIT-licensed OpenAdapt **Grade the Grader** GitHub Action (`commons/actions/grade-verifier`).

## What it checks

For every task directory (`env.yaml`, `byol_task.yaml`, or `redteam.yaml`), the Action runs `scripts/commons_ci_gate.py` and enforces:

1. **No mocks in verifiers:** Rejects `unittest.mock`, `MagicMock`, and `monkeypatch` inside `verify.py` and `hardened_verify.py`.
2. **Repeated-seed determinism and 10 clean resets:** Confirms resetting the same seed after mutation restores the exact starting state hash.
3. **Unmodified starting-state rejection:** Confirms the verifier never passes an untouched starting file.
4. **Planted wrong-state rejection:** Confirms the verifier rejects deliberate mistakes that actually modify persisted state.
5. **At least one task:** Fails when a folder holds no task, so a wrong path cannot pass with 0 checked. Set `fail-on-empty: "false"` to turn this off.
6. **Markdown step summary + JSON report:** Publishes a readable table on the pull request and writes a machine-readable JSON audit report.

## Add it to your repository in 4 lines

```yaml
name: Audit Task Verifiers
on: [pull_request]

jobs:
  grade-verifiers:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: OpenAdaptAI/OpenAdapt/commons/actions/grade-verifier@main
        with:
          all-dir: tasks/
          resets: "10"
```

To audit a single task directory instead of a parent folder, pass `submission: path/to/task` instead of `all-dir`.

## Harbor tasks

The Action also audits unmodified [Harbor](https://github.com/harbor-framework/harbor) tasks. Folders with a `task.toml` under `submission` or `all-dir` are found automatically. For nested folders, use `harbor-dir`:

```yaml
      - uses: OpenAdaptAI/OpenAdapt/commons/actions/grade-verifier@main
        with:
          harbor-dir: datasets/
```

Each `tests/test.sh` runs in Docker against the untouched environment, the task's own solution, and wrong states made from that solution. See [Harbor and Prime Intellect `verifiers`](HARBOR_AND_VERIFIERS.md) for the states, limits, and unsupported features.

## Why this matters

In our [LibreOffice Calc verifier audit](CALC_VERIFIER_AUDIT.md), an offline XML verifier accepted `22/62` wrong edits (`35.5%`) and rejected `30/41` valid edits (`73.2%`) until schema-aware untouched-surface checks and real headless LibreOffice recalculation cut both error rates to `0`. Running automated reset and wrong-state checks on every verifier pull request catches broken graders before benchmark scores are published.
