# Dense-surface study on Python 3.13 (rapidocr 3.8.4)

Python 3.13 and newer read the screen with rapidocr 3.8.4 instead of
rapidocr-onnxruntime 1.4.4 (see `openadapt_flow/vision/rapidocr_engine.py`).
Both load the same PP-OCRv4 model files, but the 3.x pipeline around them is
different code, so this reruns the study in [DENSE_SURFACE.md](DENSE_SURFACE.md)
with each engine on the same machine and compares every trial.

## Method

On 2026-12-04, on one Mac (macOS arm64, onnxruntime 1.24.3 for both), each
environment was installed from `packages/flow/uv.lock` with
`scripts/ci/locked_install.py --lock 'packages/flow[dev]'` and ran the
unchanged study:

```bash
python -m openadapt_flow.validation.dense_surface --out <dir>
```

- Python 3.12.13 with rapidocr-onnxruntime 1.4.4 (control)
- Python 3.13.7 with rapidocr 3.8.4

Each run is 480 armed clicks: 5 seeds, 12 collision classes, 2 click configs
and 4 replay conditions, at the pinned operating point.

## Results

| engine | false accept | false abort | abstain / mismatch / unreadable |
| --- | --- | --- | --- |
| rapidocr-onnxruntime 1.4.4 (3.12) | 0/480 | 379/480 (78.96%) | 347 / 32 / 0 |
| rapidocr 3.8.4 (3.13) | 0/480 | 379/480 (78.96%) | 347 / 32 / 0 |

The two runs give the same verdict on all 480 trials, for both the wrong-row
check (accept) and the correct-row check (abort), and on the structured (DOM)
path. The engines read different text in 14 trials, all under `serif_drift`
(Georgia at device scale 1): 3.8.4 split or ordered some cells differently,
for example putting the date of birth before the sex and status columns
where 1.4.4 put it after. None of those changed a verdict.

The checked-in study reports 376/480 false aborts. The 1.4.4 control here
gives 379/480, so the three-trial difference comes from this machine's
rendering, not from the engine.

## What this does not cover

One machine, one platform and the synthetic dense table only. Different
fonts, scales or apps can make the two engines split text differently in
ways this table does not exercise.
