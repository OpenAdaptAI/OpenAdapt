# Full 368-Task `OSWorld-Verified` Evaluator Coverage Audit

**Date:** 2026-12-28  
**Tool:** `scripts/commons_evaluator_audit.py`  
**Trajectory index:** `1,452` real MIT-licensed runs (`428` PASS, `1,024` FAIL) across `agent_s2_gemini_15` (`125/369`), `autoglm_15` (`161/361`), `claude4_sonnet_15` (`110/361`), and `o3_15` (`32/361`) from [`xlangai/ubuntu_osworld_verified_trajs`](https://huggingface.co/datasets/xlangai/ubuntu_osworld_verified_trajs).  
**Evaluators audited:** `368 / 369` official JSON specs from `xlang-ai/OSWorld` across 10 desktop domains.

## Key Result: 52x Audit Leverage by Ranking Evaluators First

Running `commons_evaluator_audit.py` blind on the 368 official evaluator JSONs (without reading any model trajectories or screenshots) flagged **only 7 evaluators (`1.9%` of all tasks)**, covering **`13 / 428` (`3.0%`)** of all passing runs across the four models.

All three false passes independently confirmed in our [100-run trajectory audit](OSWORLD_100_AUDIT.md) landed inside those **top 7 evaluators out of 368**:

| Rank (of 368) | Domain / Task ID | Evaluator | PASS Runs (4 models) | Structural Gap Flagged Blind | Confirmed False Pass? |
|---:|---|---|---:|---|---|
| **1** | `os / 4d117223-a354-47fb-8b45-62ab1390a95f` | `check_include_exclude` | 4 | `security_restriction_unchecked` | New high-priority suspect |
| **2** | `os / 5812b315-e7bd-4265-b51f-863c02174c28` | `check_include_exclude` | 2 | `security_restriction_unchecked` | **Confirmed (`o3_15`)** |
| **3** | `os / a462a795-fdc7-4b23-b689-e8b6df786b78` | `infeasible` | 2 | `security_restriction_unchecked` | New high-priority suspect |
| **4** | `multi_apps / 2373b66a-092d-44cb-bfd7-82e86e7a3b4d` | `file_contains, check_line_number` | 2 | `substring_numeric_mismatch` | New high-priority suspect |
| **5** | `vs_code / 7aeae0e2-70ee-4705-821d-1bba5d5b2ddd` | `check_include_exclude` | 2 | `a11y_tree_missing_error_exclusions` | **Confirmed (`autoglm_15`)** |
| **6** | `thunderbird / 15c3b339-88f7-4a86-ab16-e71c58dcb01e` | `check_accessibility_tree` | 0 | `security_restriction_unchecked` | Unpassed in 4-model sample |
| **7** | `multi_apps / 26660ad1-6ebb-4f59-8cba-a8432dfe8d38` | `file_contains` | 1 | `substring_numeric_mismatch` | **Confirmed (`autoglm_15`)** |

## Gap Breakdown Across 368 Evaluators

- `security_restriction_unchecked`: **4** evaluators
- `substring_numeric_mismatch`: **2** evaluators
- `a11y_tree_missing_error_exclusions`: **1** evaluator
- **Domains flagged:** `os` (`3`), `multi_apps` (`2`), `vs_code` (`1`), `thunderbird` (`1`).

## Why This Matters at Scale

Instead of spending human review time uniformly across thousands of model trajectories, auditing the **evaluator** first narrows 368 tasks down to the 7 highest-risk graders (**52x search-space reduction**), while keeping a separate 20% randomized audit sample across all tasks (both PASS and FAIL strata) to estimate unbiased population error rates.

Run the audit yourself on any OSWorld or Harbor/ATIF evaluator directory:

```bash
uv run python scripts/commons_evaluator_audit.py --eval-dir path/to/evaluators --json
```
