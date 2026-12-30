# OpenAdapt DriftBench Results

| Baseline | Hit@3 (upstream drift) | Wrong-version rate | False-upstream-attribution (controls) | $/incident | Total USD |
|---|---:|---:|---:|---:|---:|
| `exa` | 100.0% | 0.0% | 0.0% | $0.0070 | $0.0350 |
| `github-pypi` | 66.7% | 0.0% | 0.0% | $0.0000 | $0.0000 |
| `combined` | 100.0% | 0.0% | 0.0% | $0.0000 | $0.0000 |

## Per-Case Outcomes

| Case | Expected | `exa` | `github-pypi` | `combined` |
|---|---|---|---|---|
| `pydantic-2.12-contract-digest` | upstream drift | HIT (`exclude_if` / `2.12`) | no primary source | HIT (`exclude_if` / `2.12`) |
| `calc-verifier-audit-control` | no upstream blame | no primary source | no primary source | no primary source |
| `onnxruntime-1.24-wheel-drop` | upstream drift | HIT (`3.10` / `1.24`) | HIT (`wheel` / `1.24`) | HIT (`3.10` / `1.24`) |
| `opencv-python-4.13-macos14` | upstream drift | HIT (`14` / `4.13`) | HIT (`14` / `4.13`) | HIT (`14` / `4.13`) |
| `local-fixture-negative-control` | no upstream blame | no primary source | no primary source | no primary source |
