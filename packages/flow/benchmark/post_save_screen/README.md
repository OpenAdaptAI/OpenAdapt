# Post-save screen check: real-run evidence

The basis `post_save_screen` (level 1) means that, after the save, the form left edit mode, no error appeared, and every value the run typed was read on the screen under its label and matched. `reopened_record` (level 2) means the same check also held after the record was reopened on a fresh page load, the way a careful person reopens it.

This folder holds evidence from real headless runs on MockMed, the bundled synthetic clinic. It is in-house evidence: MockMed was changed for this work, so it is not a held-out app.

## What was run (2026-11-30 to 12-01)

`run_proof.py` records the quickstart's MockMed task in headless Chromium. It then compiles the recording as a customer without database access would get it: the system-of-record snapshots are removed, so the compiler mines an on-screen read-back for the save instead of a database check. It runs the program with the on-screen verifier only (no database or API), under the `standard` profile, and signs the run receipt.

Two choices are made by the script, standing in for the person who reviews the program:

- It keeps the read-back on the save step and removes the ones the compiler attached to four navigation clicks (#2858). Those are demonstrated read-backs that nobody admitted, and the runtime refuses to run with them.
- It uses the `permissive` policy. The strict packs (`clinical-write`, `record-write`) require a database effect and an idempotency key, which a customer without database access can't provide (#2859).

## Results

| Run | Outcome | Receipt |
| --- | --- | --- |
| Clean save, `standard` profile | `VERIFIED` | `VERIFIED`, basis `reopened_record`, level `reopened`. The post-save check read 1 of 1 fields and matched it; the form closed and no error appeared. The record, reopened on a fresh page load, showed the note again. Both the Python and JavaScript verifiers accept the receipt. |
| `?fault=partial` (the server stores the encounter without its note; the page still shows it) | Halted at the save | None: a halted durable run can still continue, so no receipt is signed. The reopened record showed 0 of 1 saved values (`run-partial-standard.txt`). |
| Clean save, `regulated` profile | Refused before running | The run gate requires a separate-session or system-of-record check (`gate-regulated.txt`). |
| `?fault=timeout` (MockMed shows "Save timed out" and the form stays open) | Halted | None. The save's expected screen never appeared. |

`probe-views.json` drives MockMed directly. For each fault mode, starting from an empty record store, it records the check right after the save and again after reopening the record:

| Fault | What the page shows after Save | After the save | After the reopen |
| --- | --- | --- | --- |
| `ok` | The encounter row `Type: Triage \| Note: <note>` | Complete | Complete |
| `timeout` | "Save timed out", form still open | Nothing read; error; form open | (not reached by the runtime) |
| `session` | The login page | Nothing read | Nothing read |
| `partial` | The note as saved; the server stored it without the note | Complete | Note missing |
| `optimistic` | The note as saved; the server refused the write | Complete | Note missing |

Right after the save, `partial` and `optimistic` look complete, because MockMed paints the saved encounter from the browser's own memory. Reopening the record loads it from the server, and the note is missing, so the runtime stops. A person who reopens the record would see the same thing.

## What a reopened check still can't see

- **Identical older records.** An older record with the same values that first appears after the save can't be told apart from the new one without record identity. The probe resets the store between faults for this reason.
- **Saves it can't reopen safely.** Reloading counts as safe when the save didn't load a new page, or when the new page's address has no query string. Otherwise, and on backends that can't reopen (desktop, Citrix, RDP), the check stays at level 1, and a value the server dropped while the page still shows it can pass.
- **Later and outbound effects.** Effects that happen on the server later, or are sent elsewhere, are outside any read-back. Every receipt lists them as not covered.

## What was changed to get here

- **MockMed record view: labelled fields.** The patient record view shows each saved encounter's fields with their labels (`Type: Triage | Note: <note>`), as a real EMR's record view does. Before, the note showed only inside the "Encounter saved" banner and an unlabelled `Triage — <note>` line, so no field-by-field read was possible.
- **MockMed record view: loaded from the server.** With the fault backend, a fresh page load reads the saved encounters from the server (`/api/db`). Before, MockMed kept them only in the page, so reopening a record showed nothing for any fault.
- **Compiler.** A same-screen read-back reads the saved value where the record shows it under its label (`effect_mining.mark_labelled_field`), not the banner the demonstration settled on.
- **Runtime.** After a complete post-save check, it reopens the record when that is safe and reads it again.

## Not shown yet

This hasn't been shown on an app that didn't motivate the work, a held-out app such as OpenEMR's encounter view.

## Files

| File | Contents |
| --- | --- |
| `receipt-ok-standard.json` | The clean save's signed receipt |
| `registry-public.json` | The public key that signed it |
| `receipt-verify-python.txt`, `receipt-verify-js.txt` | The two verifiers' output |
| `summary-ok-standard.json` | The receipt and report summary |
| `run-partial-standard.txt` | The `partial` run's halt |
| `gate-regulated.txt` | The regulated run's gate refusal |
| `probe-views.json` | The per-fault checks after the save and after the reopen |
