# Post-save screen check: real-run evidence

The receipt basis `post_save_screen` means that, after the save, the form left edit mode, no error appeared, and every value the run typed was read on the screen under its label and matched. This folder holds evidence for that claim from a real headless run. The app is MockMed, the bundled synthetic clinic. It is in-house evidence: MockMed was changed for this work, so it is not a held-out app.

## What was run (2026-11-30)

`run_proof.py` records the quickstart's MockMed task in headless Chromium. It then compiles the recording as a customer without database access would get it: the system-of-record snapshots are removed, so the compiler mines an on-screen read-back for the save instead of a database check. It runs the program with the on-screen verifier only (no database or API), under the `standard` profile, and signs the run receipt.

Two choices are made by the script, standing in for the person who reviews the program:

- It keeps the read-back on the save step and removes the ones the compiler attached to four navigation clicks. Those are demonstrated read-backs that nobody admitted, and the runtime refuses to run with them.
- It uses the `permissive` policy. The strict packs (`clinical-write`, `record-write`) require a database effect and an idempotency key, which a customer without database access can't provide.

## Results

| Run | Outcome | Receipt |
| --- | --- | --- |
| Clean save, `standard` profile | `VERIFIED` | `VERIFIED`, basis `post_save_screen`, level `same_screen`. The screen check read 1 of 1 fields and matched it; the form closed and no error appeared. Both the Python and JavaScript verifiers accept it. |
| Clean save, `regulated` profile | Refused before running | The run gate requires a separate-session or system-of-record check (`gate-regulated.txt`). |
| `?fault=timeout` (MockMed shows "Save timed out" and the form stays open) | Halted | None. The save's expected screen never appeared. |

`probe-views.json` drives MockMed directly and records the screen check for each fault mode:

| Fault | What the screen shows | Screen check |
| --- | --- | --- |
| `ok` | The encounter row `Type: Triage \| Note: <note>` | Complete |
| `timeout` | "Save timed out", form still open | Nothing read; error shown; form still open |
| `session` | The login page | Nothing read |
| `partial`, `optimistic` | The note as saved, although the server dropped or rejected it | Complete |

Why the last row passes: under `partial` the server stores the encounter with an empty note, and under `optimistic` it refuses the write. In both cases MockMed renders the saved encounter from the browser's own memory. MockMed has no screen that reads encounters back from the server: after a reload, the record view shows no encounters at all, for `ok` as well. So in MockMed no person can see the dropped note through the app.

In an app whose record view reloads from the server, a person who reopens the record would see the note missing. The post-save screen check reads the page right after the save and does not reopen, so it would still pass there. Reopening the record is the `reopened_record` check, which the runtime does not run yet. A separate session or a system-of-record read also catches it.

## What was changed to get here

- **MockMed.** The patient record view now shows each saved encounter's fields with their labels (`Type: Triage | Note: <note>`), as a real EMR's record view does. Before, the note showed only inside the "Encounter saved" banner and an unlabelled `Triage — <note>` line, so no field-by-field read was possible.
- **Compiler.** A same-screen read-back now reads the saved value where the record shows it under its label (`effect_mining.mark_labelled_field`). Before, it read the stable region the demonstration settled on, which on MockMed was the banner, and the verifier rightly refused banner text as not the field.

## Not shown yet

This has not yet been shown on an app that didn't motivate the work (a held-out app such as OpenEMR's encounter view).

## Files

| File | Contents |
| --- | --- |
| `receipt-ok-standard.json` | The signed receipt |
| `registry-public.json` | The public key that signed it |
| `receipt-verify-python.txt`, `receipt-verify-js.txt` | The two verifiers' output |
| `summary-ok-standard.json` | The receipt and report summary |
| `gate-regulated.txt` | The regulated run's gate refusal |
| `probe-views.json` | The per-fault screen checks |
