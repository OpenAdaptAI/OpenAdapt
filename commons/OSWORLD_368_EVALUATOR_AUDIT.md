# Static Rule Scan of 368 `OSWorld-Verified` Evaluators (Development Notes)

**Date:** 2026-12-28  
**Tool:** `scripts/commons_evaluator_audit.py`  
**Important methodological note:** The static rules in `commons_evaluator_audit.py` were developed using the three confirmed false passes from our [100-run trajectory audit](OSWORLD_100_AUDIT.md) as development examples. Running those rules on the 368 `OSWorld-Verified` JSON files is therefore an **in-sample sanity check**, not an out-of-sample recall benchmark.

## What Our Self-Audit Found

An internal audit of the first version of `commons_evaluator_audit.py` caught four important limits that we fixed in the scanner:

1. **External helper scripts cannot be judged from JSON alone:** Several `os` tasks (such as `4d117223`) delegate their real checks to an external `eval.sh` script. The updated scanner marks these as `uninspected_external_script: true` instead of flagging them as missing checks.
2. **`infeasible` tasks are not content checks:** Tasks whose evaluator is `func: "infeasible"` pass when the agent declares `FAIL`, so they are now excluded from static content rules.
3. **Composite evaluators:** Earlier code inspected only `expected[0]` on multi-rule evaluators; the updated scanner inspects all expected rules.
4. **Static rules miss new failure modes:** None of the five other visually flagged trajectories in `OSWORLD_100_AUDIT.md` fired on these static rules.

## How to Use Static Scans Responsibly

- Use `commons_evaluator_audit.py` as a fast pre-filter to spot repeated known patterns in new evaluator PRs.
- To measure real precision and recall, freeze the rule set and test it on an unseen benchmark (for example WorkArena, Harbor, or AndroidWorld) where the rules were not written from the failures.
- Always pair static scans with a separate randomized audit across both `PASS` and `FAIL` trajectories to estimate population error rates.

```bash
uv run python scripts/commons_evaluator_audit.py --eval-dir path/to/evaluators --json
```
