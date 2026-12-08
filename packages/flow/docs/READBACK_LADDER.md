# How a save was checked

Every save a run makes is checked at one check level
([`check_level.py`](../openadapt_flow/check_level.py)). The run's report
records the level for each save (`readback.saves`) and for the run
(`readback.checked_how`, the weakest save). The agent result carries it as
`checked_how` and `checked_how_label`.

| `checked_how` | Label | What happened | Tier |
|---|---|---|---|
| `unchecked` | Not checked | Nothing confirmed the save | none |
| `same_screen` | Checked on the screen | The expected value was read in a bounded region on the current screen | 4 |
| `reopened` | Reopened in the same session | The acting session reset its state, found the record again and read it | 3 |
| `separate_session` | Checked in a separate session | A separately signed-in session opened the record and read it (`ui_readback` or `fresh_session`) | 2 |
| `system_of_record` | Checked in your system's records | An API, database or FHIR read, or a read of a file the system itself wrote (`artifact_producer: system_of_record`), found the record | 1 |

## What makes a run VERIFIED

Each production execution profile sets a floor for `VERIFIED`:

- **Standard** defaults to `same_screen` (tier 4). Any confirmed check (`same_screen`, `reopened`, `separate_session`, or `system_of_record`) makes a run `VERIFIED`, while `report.json` (`readback.checked_how`) and the run receipt (`effect_tier_reached`) record the exact level reached. This works out of the box on in-place field or grid edits without a separate post-save screen and on non-idempotent portals or wizards that cannot reload, while still refusing `unchecked`.
- **Regulated** defaults to `separate_session` (tier 2): every save must be read back independently of the acting session (`separate_session` or `system_of_record`), and OpenAdapt Cloud countersigns tier 1 (`system_of_record`) only.

When a run's saves are all confirmed, but at least one was checked below the active floor (for example `same_screen` or `reopened` under `Regulated`, or below a workflow's `minimum_readback`), the run ends `COMPLETED_UNVERIFIED`. The report sets `readback.below_minimum`, and the agent says `not_sure_if_saved` with reason `checked_below_minimum`: a person checks the record.

The run receipt's word follows `openadapt_types.check_level`. A run checked on the acting screen is `VERIFIED` on its receipt only with basis `post_save_screen` (or `reopened_record` after a reopen), which needs each save's post-save screen check (`readback.saves[].screen_check`) to say the form left edit mode, no error was shown, and every typed value was read under its label and matched. The runtime records that check in a browser; without it the receipt says `RECORDED` ([RECEIPTS.md](RECEIPTS.md)). When the runtime could also reopen the record on a fresh page load and read every value again, a save confirmed on the screen counts as `reopened` (level 2) in `readback.saves[].checked_how`, and a reopen that doesn't show every value stops the run.

A workflow or `verify.yaml` can declare `minimum_readback` (`same_screen`, `reopened`, `separate_session`, or `system_of_record`) to raise a profile's floor; it never lowers `Regulated` below `separate_session`. `qualify` enforces the same minimum before the workflow ships (`minimum_readback` in `verify.yaml`, or the older `minimum_effect_strength`), and a workflow that sets a stricter minimum refuses to run with a weaker verifier.

## How Flow reopens a record without configuration

A reopen earns the `reopened` level only when its navigation contains a
state reset Flow recognizes (a submitted search, a reload, a reopened
window). Without one the read could come from a form buffer or a page the
save left behind, so it counts as `same_screen`, however many steps it has.

From the demonstration, the compiler learns:

- **A search by the reference number.** The save's screen showed exactly one
  new number (an encounter, claim or confirmation number) that the person did
  not type. The check reads that number from the same place after the run's
  save and types it into the search. No number, or two, halts the check. The
  number is never written to the report.
- **A search by this run's input.** After the save, the person typed one of
  the run's inputs into a search and submitted it. The check replays that
  search with the run's value. A search for the patient finds the patient's
  latest matching record whether or not this save landed, so it confirms only
  when the save showed a reference number and the record it opens shows that
  number and no other. Otherwise the check halts: an older note with the same
  text must not confirm a save that failed.
- **A read-only guard.** No step of a reopen may press a save, submit or
  delete chord, click a control labelled with a commit word, or click where
  no label can be read. See [`LIMITS.md`](LIMITS.md) for what the guard
  can't see.

Learned checks confirm nothing until a person admits them
(`openadapt-flow check admit`).

A separate browser session (`ui_readback`) can also open the record by the
number the save assigned: `ui_readback.reference` reads it from the run's
page URL or screen and fills it into `record_url`.
The acting browser must expose a readable URL that establishes a different
view. An unavailable URL leaves independence unknown and cannot confirm the save.

With `ui_readback.final`, an unreadable or refused document keeps the entry
waiting. Restarting a fixed-target workflow with no parameters also stops
while its final check is owed. Older entries without an input digest require
reconciliation when their configuration or record identity cannot be established.

## A fresh session on desktop and RDP/Citrix

`effects.kind: fresh_session` reads the record somewhere that never held
the typed value, so a form buffer or a client cache can't confirm a save
that wasn't persisted. That is tier 2, check level `separate_session`, so it
counts toward `VERIFIED` under Standard and Regulated.

```yaml
effects:
  kind: fresh_session
  fresh_session:
    surface: rdp                 # or desktop
    rdp:
      host: 10.0.0.5
      username_env: CHECK_RDP_USER       # a separate, read-only account
      password_env: CHECK_RDP_PASSWORD
      acting_username_env: RUN_RDP_USER  # refused if it is the same account
    start:                       # optional: open the app in the new session
      - {action: key, key: "win+r"}
      - {action: type, text: "C:\\App\\app.exe"}
      - {action: key, key: enter}
    ready_text: Patient search
```

- **desktop** starts a new process of the app after the save: `command`
  runs on the machine Flow runs on, or `start` steps open it through the
  run's own desktop. A launch that exits within `handoff_grace_s` was handed
  to the running window (a single-instance app) and halts the check. The new
  process is stopped afterwards.
- **rdp** opens a second RDP session with the account in `username_env` and
  `password_env`, and closes it afterwards. It refuses the run's own
  account when `acting_username_env` names it. Credentials never appear in
  reasons or reports.

In the new session Flow runs `start`, waits for `ready_text`, then replays
the effect's learned reopen (the admitted search by a run input or by the
reference number, which is read in the acting session). The read-only guard
covers every step.

Limits:

- It is tested only on scripted backends over the MockMed fault server. No
  live desktop app, RDP host or Citrix session runs in CI.
- A relaunched desktop process runs as the same OS user and may share local
  caches or files with the acting process. A single-instance app that keeps
  its launcher running isn't detected.
- The learned reopen must work from the new session's start screen (for
  example a search box that is always shown); otherwise add `start` steps.
- Citrix: a second published-app session from the same broker may share a
  server-side cache. Qualify it before relying on it.
- A second concurrent session may use a license seat.

The browser read-back requires `ui_readback.sign_in.post_url`: the deployment's
explicit authentication POST endpoint on the sign-in page's origin. The selected
native form, including submitter overrides, must match that endpoint and POST
method. One navigation POST is allowed immediately at submit, in the selected
frame; the allowance is consumed before the request continues. Unknown or
unconfigured authentication requests are refused.
