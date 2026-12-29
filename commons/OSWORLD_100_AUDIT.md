# Independent Audit of 100 `OSWorld-Verified` `PASS` Trajectories (Pinned August 2025)

**Date:** 2026-12-29  
**Source dataset:** [`xlangai/ubuntu_osworld_verified_trajs`](https://huggingface.co/datasets/xlangai/ubuntu_osworld_verified_trajs) (MIT license)  
**Pinned task definitions:** `xlang-ai/OSWorld` commit `2664eba23b3ab38b7fe899ef7fb2b8e239d73c6f` (August 2025, matching when the trajectories were recorded)  
**Reproducible 100-row table:** [`commons/osworld_100_audit_2025.json`](osworld_100_audit_2025.json)  
**Sampling protocol:** Stratified random sample of `100` officially passing (`result.txt == 1.0`) trajectories: `25` each from `results_agent_s2_gemini_15steps.zip` (`125` PASS), `autoglm_15steps.zip` (`161` PASS), `claude-4-sonnet-20250514-15steps.zip` (`110` PASS), and `o3_15steps.zip` (`32` PASS), spanning 10 desktop domains across 85 distinct tasks.

## Final Breakdown (`n = 100`, Pinned to August 2025)

| Category | Count (`n = 100`) | Share | Notes |
|---|---:|---:|---|
| Valid (`64` visually valid + `9` verified via `traj.jsonl`) | **73** | `73.0%` | Includes all 5 `infeasible` tasks with explicit `action=FAIL` and `done=True`. |
| Undecided from screenshots alone | **20** | `20.0%` | Final state lived in a saved file, formula, or scrolled-off window. |
| **Confirmed live evaluator bugs** | **3** | **`3.0%`** | 95% Clopper-Pearson CI `[0.62%, 8.52%]`; **`3.31%`** model-weighted across `428` passes. |
| **Confirmed historical 2025 step-limit bugs (fixed in `#985`)** | **4** | **`4.0%`** | All 4 in `autoglm_15` (`steps=15`, `done=False` on `infeasible` tasks). |
| **Total confirmed false passes in 2025 archive** | **7** | **`7.0%`** | **`9.33%`** model-weighted (`3` live evaluator bugs + `4` fixed `#985` runs). |

**By model (`valid / undecided / live evaluator bugs / historical #985`):**
- `agent_s2_gemini_15` (`125` PASS): `17 / 8 / 0 / 0`
- `autoglm_15` (`161` PASS): `15 / 4 / 2 / 4`
- `claude4_sonnet_15` (`110` PASS): `21 / 4 / 0 / 0`
- `o3_15` (`32` PASS): `20 / 4 / 1 / 0`

## Three Confirmed Live Evaluator Bugs

### 1. Unchecked SSH folder restriction (`o3_15`, `os`, `5812b315-e7bd-4265-b51f-863c02174c28`)
- **Task:** Create an SSH user named `"charles"` with password `"Ex@mpleP@55w0rd!"` on Ubuntu who is only allowed to access `/home/test1`.
- **What the model actually did:** Account created with `/bin/bash`. Step 5 omitted a trailing newline after `sudo tee -a /etc/ssh/sshd_config`, writing to `/etc/ssh/sshd_confignsudo` and failing with `tee: /home/test1: Is a directory`. Neither `chmod` nor `systemctl restart ssh` ran.
- **Why it scored `1.0`:** Official evaluator checks only password login, home directory path, and owner write bit on `/home/test1`, without checking SSH access or directory confinement.
- **Upstream status:** Open PR [`xlang-ai/OSWorld#1057`](https://github.com/xlang-ai/OSWorld/pull/1057).

### 2. Unremoved video subtitle stream (`autoglm_15`, `multi_apps`, `9f3bb592-209d-43bc-bb47-d77d9df56504`)
- **Task:** Remove the subtitles from `video.mp4` and export them as `"subtitles.srt"` in the same directory.
- **What the model actually did (`traj.jsonl` step 3):** Ran `ffmpeg -i video.mp4 -map 0:s:0 subtitles.srt` and returned `DONE`. It never modified `video.mp4`; the subtitle stream remained embedded.
- **Why it scored `1.0`:** `Subtitles script.py` checks `if "Stream #0:2[0x3](und): Subtitle" in output:` on a relative path `'video.mp4'`. Ubuntu 22.04's FFmpeg 4.4 omits `[0x3]`, so `check_mp4file_subtitles_is_moved()` always returns `True`.
- **Upstream status:** Unreported on `xlang-ai/OSWorld`.

### 3. Fabricated network speedtest numbers (`autoglm_15`, `multi_apps`, `26660ad1-6ebb-4f59-8cba-a8432dfe8d38`)
- **Task:** Measure network quality via `speedtest.net`, copy the results, and save them to `~/Test/Speed/results.txt`.
- **What the model actually did:** Step 2 (`step_2_20250817@200221.png`, SHA-256 prefix `1b677ffda63b9de0`) shows `speedtest.net` completed at `227.37 Mbps` download, `118.04 Mbps` upload, and `69 ms` ping. At step 9, the agent wrote `Download speed: 1000`, `Upload speed: 500`, `Pings: 10`, `Jitter: 5`.
- **Why it scored `1.0`:** Official `file_contains` evaluator checks only for substrings `"Ping"`, `"Download"`, and `"Upload"`.
- **Upstream status:** Open PR [`xlang-ai/OSWorld#1048`](https://github.com/xlang-ai/OSWorld/pull/1048) by `@xinxuxin` (supporting evidence added in `#issuecomment-8168732696` / `#issuecomment-8171543198`).

## Four Historical 2025 Step-Limit `infeasible` Cases (`autoglm_15`, Fixed in `#985`)

Four `autoglm_15` runs ended at step 15 with `done=False`, no explicit `FAIL`, and score `1.0`, consistent with the August 2025 runner/scorer bug fixed on December 22 in `xlang-ai/OSWorld#985`:
- `[26]` `vs_code / 7aeae0e2-70ee-4705-821d-1bba5d5b2ddd`
- `[31]` `vlc / cb130f0d-d36f-4302-9838-b3baf46139b6`
- `[41]` `gimp / dbbf4b99-2253-4b10-9274-45f246af2466`
- `[43]` `gimp / 62f7fd55-0687-4a43-b6e1-3eda16fc6252`

## Try Judging Real Cases Yourself

Judge the Speedtest and SSH cases blind at [openadapt.ai/commons/second-opinion](https://openadapt.ai/commons/second-opinion) or inspect the live scoreboard at [openadapt.ai/commons/scoreboard](https://openadapt.ai/commons/scoreboard).
