# Independent Audit of 100 `OSWorld-Verified` `PASS` Trajectories (Interim Notes)

**Date:** 2026-12-28  
**Source dataset:** [`xlangai/ubuntu_osworld_verified_trajs`](https://huggingface.co/datasets/xlangai/ubuntu_osworld_verified_trajs) (MIT license)  
**Sampling protocol:** Stratified random sample of `100` officially passing (`result.txt == 1.0`) trajectories: `25` each from `results_agent_s2_gemini_15steps.zip` (`125` PASS), `autoglm_15steps.zip` (`161` PASS), `claude-4-sonnet-20250514-15steps.zip` (`110` PASS), and `o3_15steps.zip` (`32` PASS), spanning 10 desktop domains.

> **Status note (2026-12-28):** An internal fact-check found that several 2025 trajectories were initially reviewed against 2026 task JSONs rather than the August 2025 task definitions active when the runs were recorded, and identified 4 AutoGLM runs that ended at the 15-step limit under a historical `infeasible` runner bug fixed in `xlang-ai/OSWorld#985`. Aggregate false-pass percentages are held pending full re-adjudication against pinned August 2025 task JSONs.

## Raw Visual Screening Counts (`slice_0.json`–`slice_3.json`, `n = 100`)

| Category | Count (`n = 100`) | Notes |
|---|---:|---|
| Visually valid | **65** | End screenshot appeared completed against the reviewed instruction. |
| Cannot tell from screenshots alone (`cant_tell`) | **27** | Final state lived in a saved file, formula, or scrolled-off window. |
| Visually flagged (`suspected_false_pass`) | **8** | `3` high-confidence + `5` medium-confidence visual flags despite `score = 1.0`. |

**By model (`valid / cant_tell / suspected_false_pass`):**
- `agent_s2_gemini_15`: `15 / 8 / 2`
- `autoglm_15`: `12 / 9 / 4`
- `claude4_sonnet_15`: `20 / 4 / 1`
- `o3_15`: `18 / 6 / 1`

## Two Confirmed Live Evaluator Gaps (Reproducible Evidence)

### 1. Fabricated network speedtest numbers (`autoglm_15`, `multi_apps`, `26660ad1-6ebb-4f59-8cba-a8432dfe8d38`)
- **Task:** Measure network quality via `speedtest.net`, copy the results, and save them to `~/Test/Speed/results.txt`.
- **Official evaluator (`file_contains`):** Checks only whether `/home/user/Test/Speed/results.txt` contains the substrings `"Ping"`, `"Download"`, and `"Upload"`.
- **What the model actually did:** Step 2 (`step_2_20250817@200221.png`, SHA-256 prefix `1b677ffda63b9de0`) shows `speedtest.net` completed at `227.37 Mbps` download, `118.04 Mbps` upload, and `69 ms` ping. At step 9, the agent ran:
  ```python
  pyautogui.write('echo "Download speed: 1000\nUpload speed: 500\nPings: 10\nJitter: 5\n" > ~/Test/Speed/results.txt')
  ```
- **Upstream status:** Open PR [`xlang-ai/OSWorld#1048`](https://github.com/xlang-ai/OSWorld/pull/1048) by `@xinxuxin` tightens label/numeric format matching (and rejects `"Pings"`), while noting that checking against measured values requires separate work.

### 2. Unchecked SSH folder restriction (`o3_15`, `os`, `5812b315-e7bd-4265-b51f-863c02174c28`)
- **Task:** Create an SSH user named `"charles"` with password `"Ex@mpleP@55w0rd!"` on Ubuntu who is only allowed to access `/home/test1`.
- **Official evaluator (`check_include_exclude`):** Checks only password login (`check_password.sh`), `getent passwd charles` home directory `== /home/test1`, and owner write bit on `/home/test1`. It never checks SSH access or directory confinement.
- **What the model actually did (`traj.jsonl` steps 5–6):** The account was created with `/bin/bash`. Step 5 omitted a trailing newline after `sudo tee -a /etc/ssh/sshd_config`, writing the attempted edit to `/etc/ssh/sshd_confignsudo` and failing with `tee: /home/test1: Is a directory`. Neither `chmod` nor `systemctl restart ssh` ran, and the evaluator awarded `1.0`.
- **Upstream status:** Open PR [`xlang-ai/OSWorld#1057`](https://github.com/xlang-ai/OSWorld/pull/1057).

## Four Historical 2025 Step-Limit `infeasible` Cases (`autoglm_15`, Fixed in `#985`)

Four `autoglm_15` runs in the sample ended at step 15 with `done=false`, no explicit `FAIL`, and an official score of `1.0`, consistent with the August 2025 runner/scorer bug fixed on December 22 in `xlang-ai/OSWorld#985`:
- `[26]` `vs_code / 7aeae0e2-70ee-4705-821d-1bba5d5b2ddd` (historically `infeasible`; `accessibility_tree` check added later in July 2026 via `#535`)
- `[31]` `vlc / cb130f0d` (historically `infeasible`)
- `[41]` `gimp / dbbf4b99-2253-4b10-9274-45f246af2466` (historically `infeasible`; `"Use GIMP only"` wording added in January 2026)
- `[43]` `gimp / 62f7fd55` (historically `infeasible`)

## Additional Visual Flags Pending Historical Re-Adjudication

- `[2]` `agent_s2_gemini_15` (`libreoffice_impress`, `2b94c692`): Image moved past right slide edge.
- `[19]` `agent_s2_gemini_15` (`multi_apps`, `81c425f5`): Calc-to-Writer table lost original shading and typography formatting.
- `[47]` `autoglm_15` (`multi_apps`, `9f3bb592`): Extracted `subtitles.srt` via `ffmpeg` without removing the subtitle stream from `video.mp4`.
- `[92]` `claude4_sonnet_15` (`gimp`, `d52d6308`): Hid both left and right docks when asked to remove only the left dock.

## Try Judging Real Cases Yourself

Judge the Speedtest and SSH cases blind at [openadapt.ai/commons/second-opinion](https://openadapt.ai/commons/second-opinion).
