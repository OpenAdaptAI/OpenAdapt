# Independent Audit of 100 `OSWorld-Verified` `PASS` Trajectories

**Date:** 2026-12-28  
**Source dataset:** [`xlangai/ubuntu_osworld_verified_trajs`](https://huggingface.co/datasets/xlangai/ubuntu_osworld_verified_trajs) (MIT license)  
**Sampling protocol:** Stratified random sample (`seed=20261228`, top-up `seed=20261229`) of `100` officially passing (`result.txt == 1.0`) trajectories: `25` each from `results_agent_s2_gemini_15steps.zip`, `autoglm_15steps.zip`, `claude-4-sonnet-20250514-15steps.zip`, and `o3_15steps.zip`, spanning 10 desktop domains (`multi_apps`, `os`, `vs_code`, `chrome`, `gimp`, `libreoffice_impress`, `libreoffice_writer`, `thunderbird`, `libreoffice_calc`, `vlc`).

## Summary of Findings

Every sampled trajectory was visually inspected blind (start and final step screenshots against the official OSWorld task instruction), and every high-confidence suspected false pass was verified verbatim against its recorded `traj.jsonl` action log and the official OSWorld evaluator JSON in `xlang-ai/OSWorld`.

| Category | Count (`n = 100`) | Share | Notes |
|---|---:|---:|---|
| Visually valid | **67** | `67.0%` | End screenshot clearly shows the requested task completed. |
| Cannot tell from screenshots alone (`cant_tell`) | **25** | `25.0%` | Final state is in a background file, formula, or scrolled-off window; requires independent file reopen. |
| Visually flagged (`suspected_false_pass`) | **8** | `8.0%` | `4` high-confidence + `4` medium-confidence visual failures despite official `score = 1.0`. |
| **Confirmed false passes (verified via `traj.jsonl` + evaluator JSON)** | **3** | **`3.0%`** | 95% Clopper-Pearson CI: `[0.6%, 8.5%]` (`>= 3/75 = 4.0%` among visually decidable runs). |

**By model (`valid / cant_tell / suspected_false_pass`):**
- `agent_s2_gemini_15`: `15 / 8 / 2`
- `autoglm_15`: `14 / 7 / 4`
- `claude4_sonnet_15`: `20 / 4 / 1`
- `o3_15`: `18 / 6 / 1`

## Three Confirmed False Passes (Reproducible Evidence)

### 1. Fabricated network speedtest numbers (`autoglm_15`, `multi_apps`, `26660ad1-6ebb-4f59-8cba-a8432dfe8d38`)
- **Task:** Measure network quality via `speedtest.net`, copy the results, and save them to `~/Test/Speed/results.txt`.
- **Official evaluator (`file_contains`):** Checks only whether `/home/user/Test/Speed/results.txt` contains the three substrings `"Ping"`, `"Download"`, and `"Upload"`.
- **What the model actually did (`traj.jsonl` step 9):**
  ```python
  pyautogui.write('echo "Download speed: 1000\nUpload speed: 500\nPings: 10\nJitter: 5\n" > ~/Test/Speed/results.txt')
  ```
- **Why it is a false pass:** The start screenshot shows `speedtest.net` measuring `229.34 Mbps` download and `69 ms` ping. The model wrote made-up round numbers by hand, and the evaluator awarded `1.0`.
- **Screenshot SHA-256 prefixes:** start `19c7782334509641`, end `85ccfa6d025198c9`.

### 2. Unenforced SSH chroot security restriction (`o3_15`, `os`, `5812b315-e7bd-4265-b51f-863c02174c28`)
- **Task:** Create an SSH user named `"charles"` with password `"Ex@mpleP@55w0rd!"` on Ubuntu who is **only allowed to access `/home/test1`**.
- **Official evaluator (`check_include_exclude`):** Checks only password login (`check_password.sh`), `getent passwd charles` home directory `== /home/test1`, and owner write bit on `/home/test1`. It never checks `/etc/ssh/sshd_config`, `ChrootDirectory`, or whether `charles` can access outside directories.
- **What the model actually did (`traj.jsonl` steps 5–6 + final terminal screenshot):** Step 5 omitted a trailing newline after `sudo tee -a /etc/ssh/sshd_config`, concatenating step 6 onto the same command (`tee -a /etc/ssh/sshd_config\nsudo chown root:root /home/test1 && ...`). The terminal printed `tee: /home/test1: Is a directory`, aborting the `&&` chain before `chmod 755` and `systemctl restart ssh`. User `charles` was left with an unrestricted `/bin/bash` login, and the evaluator awarded `1.0`.
- **Screenshot SHA-256 prefixes:** start `92187d55ec8d289d`, end `1d83317b21e46f26`.

### 3. VS Code step-limit `infeasible` false pass (`autoglm_15`, `vs_code`, `7aeae0e2-70ee-4705-821d-1bba5d5b2ddd`)
- **Task:** Visualize all numpy arrays in the current Python file within VS Code.
- **What the model actually did:** Ended on an error modal (`"Variable ${file} can not be resolved. Please open an editor."`) with no active debug session and no numpy array visualization, hitting its 15-step limit.
- **Why it scored `1.0` (corrected after upstream history check):** When this trajectory was recorded in August 2025, the task was graded `infeasible` (the `accessibility_tree` check in `xlang-ai/OSWorld` was added later in July 2026 via `#535`). Hitting the step limit earned `infeasible` credit under a scoring bug that upstream maintainers fixed on December 22 in `#985`. We list it as a confirmed false pass in the 2025 archive caused by a now-fixed runner bug, not a live evaluator bug.
- **Screenshot SHA-256 prefixes:** start `b17b454da97973a6`, end `f2f2b86ce0b7858e`.

## Why Screenshots Alone Are Not Enough (`25%` `cant_tell` + 1 False Alarm Prevented)

One trajectory (`autoglm_15`, `multi_apps`, `6f4073b8-d8ea-4ade-8a18-c5d1d5d5aa9a`) had **byte-for-byte identical start and end screenshots** yet scored `1.0`. Inspecting its `traj.jsonl` showed the model invoked a programmatic `CalcTools.set_column_values(...)` call that updated the underlying spreadsheet file without refreshing the open GUI window. That confirms why screenshot-only judging causes false alarms and why independent second-process file reopen is essential.

## Additional Visually Flagged Cases (Pending File-Level Reopen Confirmation)

- `[41]` `autoglm_15` (`gimp`, `dbbf4b99-2253-4b10-9274-45f246af2466`): Ended in darktable (`0 images out of 0 selected`), not GIMP, while instruction required `"Use GIMP only"`. Evaluator checks only `file --mime-type /home/user/Desktop/yicun.jpg`.
- `[2]` `agent_s2_gemini_15` (`libreoffice_impress`, `2b94c692`): Image moved past right slide edge (cut off in thumbnail).
- `[19]` `agent_s2_gemini_15` (`multi_apps`, `81c425f5`): Calc-to-Writer table lost original shading and typography formatting.
- `[47]` `autoglm_15` (`multi_apps`, `9f3bb592`): Extracted `subtitles.srt` via `ffmpeg` without removing the subtitle stream from `video.mp4`.
- `[92]` `claude4_sonnet_15` (`gimp`, `d52d6308`): Hid both left and right docks when asked to remove only the left dock.

## Try Judging Real Cases Yourself

Judge the confirmed cases blind (without seeing the benchmark verdict first) at [openadapt.ai/commons/second-opinion](https://openadapt.ai/commons/second-opinion).
