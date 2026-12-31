# OpenAdapt Desktop

[![Tests](https://github.com/OpenAdaptAI/OpenAdapt/actions/workflows/packages.yml/badge.svg?branch=main)](https://github.com/OpenAdaptAI/OpenAdapt/actions/workflows/packages.yml)
[![Python 3.11 | 3.12](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/desktop/LICENSE)

OpenAdapt Desktop automates repeated data entry in the apps your team already
uses: web apps, electronic medical records (EMRs), insurance portals, desktop
apps, and apps reached over RDP or Citrix. You, or an AI agent, do the task
while OpenAdapt records it. An agent running on your computer can drive the
recording ([openadapt-agent](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/agent) `serve --authoring`) in native Windows apps, through the same Windows input layer replay
uses, and over RDP or Citrix, from the client window's pixels alone. The
recording marks each step as done by the agent or by a person, and a person
accepts it before it's used. A ChatGPT or Claude.ai session that connects
through Desktop guides a person in those apps instead of driving them.
OpenAdapt compiles one or more recordings into a program that runs on your computer
and repeats the task for each item on a list. Before it types, it checks that
the screen shows the right record. After it saves, it reads the record back to
confirm the save, once you've told it how. When something doesn't match, it
stops and asks a person. A healthy run makes no calls to a generative AI model.

It's for teams that type the same fields into the same systems every day, and
for the developers and IT staff who set it up for them. This repository holds
the desktop app (Tauri and React) and the Python engine it runs locally. The
compiler and runtime are in
[`packages/flow`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/flow).

## Quick start

To see it work without building the app, run the same sample as the app's
**See it work on a sample app** button. It takes about two minutes and needs
Python 3.11 or 3.12.

```bash
pip install openadapt
openadapt flow tutorial --break-it
```

It starts a made-up clinic app in a hidden browser, records a task, compiles
it, and runs it twice. The first run saves a note and confirms the save by
reading the record back. The second run uses a backend that drops the save
after the screen says "saved", and OpenAdapt stops instead of reporting
success. The reports are written under `tutorials/`. The first run downloads
Chromium (about 300 MB).

In the output, *system of record* means the sample app's database, `VERIFIED`
means the save was read back, and `HALTED` means it stopped. A warning that
patient data isn't scrubbed is expected, because the sample's patients are
made up.

To run the desktop app from source, install
[uv](https://docs.astral.sh/uv/), [Rust](https://rustup.rs), Node.js 22, and
the [Tauri prerequisites](https://v2.tauri.app/start/prerequisites/) for your
operating system. Then:

```bash
git clone https://github.com/OpenAdaptAI/OpenAdapt.git
cd OpenAdapt/packages/desktop
uv sync --python 3.12 --extra dev --extra build
npm ci
uv run python scripts/dev_sidecar.py
npm run tauri dev
```

`scripts/dev_sidecar.py` connects the app to the engine in your checkout. On
Windows, run it with `--frozen` to build the packaged engine instead; that
takes several minutes.

If the app is already running, launching it again brings the existing window
forward and does not start a second engine.

## How it works

1. **Show it.** Do the task, or let an AI agent do it, on a test record, in
   the app where you already do it.
2. **Check it.** Confirm what the task changes, how OpenAdapt makes sure it's
   on the right record, and how it confirms the save. Run one practice item,
   then approve the task.
3. **Run it.** Paste a list, open a spreadsheet saved as CSV, or type one
   item. OpenAdapt works through the list. Before each save, it shows you the
   filled form and waits for you to approve. After each save, it checks the
   record.

<p align="center">
  <img src="https://raw.githubusercontent.com/OpenAdaptAI/OpenAdapt/main/packages/desktop/docs/assets/operator/tasks.png" width="860" alt="OpenAdapt Desktop Tasks screen with synthetic data: three tasks, each with one status and one next step">
</p>

The app has three main tabs. **Tasks** shows each task's next step.
**Needs you** holds every item OpenAdapt stopped on, each with one question to
answer. **Results** shows what got done and checked, what needed a person, the
wrong-record saves it prevented, and an estimate of time saved that shows its
own baseline. Settings and the advanced tools are behind the gear menu.

<p align="center">
  <img src="https://raw.githubusercontent.com/OpenAdaptAI/OpenAdapt/main/packages/desktop/docs/assets/operator/needs-you.png" width="430" alt="Needs you with synthetic data: OpenAdapt was given member M-4821, the screen showed M-4822, and it stopped before saving">
  <img src="https://raw.githubusercontent.com/OpenAdaptAI/OpenAdapt/main/packages/desktop/docs/assets/operator/results.png" width="430" alt="Results with synthetic data: items done and checked, items that needed a person, one wrong-record save prevented, and a labeled time estimate">
</p>

Each item ends with one of these results, taken from the engine's outcome for
that run:

| Result | What it means |
| --- | --- |
| Done and checked | It saved the entry and read the record back to confirm it. |
| Stopped before saving | Something didn't match, so it stopped before changing anything. Nothing was written. |
| Check the record | A save may have gone through. A person checks the record before anything is retried. OpenAdapt never retries it on its own. |
| Finished, not checked | It did the steps but didn't confirm the saved result. |
| Didn't finish | It couldn't complete the task. The result says whether anything could have been written. |
| Didn't start | It refused before it touched the app. Nothing was written. |

The app shows "Nothing was written" only when the engine's outcome proves it.
The screenshots use synthetic data from the app's fixture harness.

## When the app's screen changes

A recorded browser script, such as one from Playwright codegen, finds each
target with one locator and fails when that locator stops matching. OpenAdapt
keeps several ways to find each target: the app's structure (the web page's
elements or the accessibility tree) when there is one, then the target's
appearance, its text, and its position on screen. When a layout, label, or
theme changes, the run tries them in that order and continues on a valid
match. If nothing matches, it stops at that step instead of clicking something
that looks close, and a person can show OpenAdapt the right way from
**Needs you**. OpenAdapt records each fallback as a proposed repair and never
changes the task on its own.

In Flow's [drift benchmark](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/benchmark/structural_action/STRUCTURAL_ACTION.md),
a synthetic page of 21 buttons was redrawn with 15 of them moved, relabeled,
and re-themed. Every button kept its element ID. Lookup by structure found
all 21. Matching on the screen alone found only the 6 that didn't change. On
apps with no structure to read, such as a Citrix window, OpenAdapt has only the
screen to go on, so a redesign is more likely to stop a run.

<p align="center">
  <img src="https://raw.githubusercontent.com/OpenAdaptAI/OpenAdapt/main/packages/flow/docs/showcase/demo.gif" width="860" alt="One recording replayed by openadapt-flow on the interface it was recorded on and, side by side, under a theme it had never seen">
</p>

The recording above comes from openadapt-flow, the runtime this app runs.
Every frame is a screenshot the replayer saved.

## How it confirms a save

The right-record check before typing reads the screen, so it needs no other
access. Confirming a save afterwards checks observable evidence and records the
exact check level (`same_screen`, `reopened`, `separate_session`, or
`system_of_record`) on the run report and receipt:

- **On the screen out of the box** (`same_screen` or `reopened`): OpenAdapt
  checks the expected values in bounded screen or accessibility regions right
  on the current view (working even on in-place field or grid edits with no
  separate post-save screen, and on non-idempotent portals or wizards that
  cannot reload), or by reopening the record when a recording demonstrates how.
- **Through a separate session or backend store when available**
  (`separate_session` or `system_of_record`): a separate read-only session, or
  a read-only API, database view (REST, GraphQL, FHIR, or SQL), or exported
  file/PDF connected once in the deployment settings file that **Run it**
  takes. Regulated runs require `separate_session` or `system_of_record`.

Without a confirmed check (or when a check falls below the profile or workflow
minimum), a completed run shows **Finished, not checked** and doesn't count as
done.

## Answering a stop from your phone

When a run stops and needs a person, or a save waits for your approval, you can
answer from your phone. The app pairs the phone with a one-time QR code and a
matching code. The phone shows one card per decision: what the run stopped on,
or the values a save will write, and only the choices allowed at that point.
Tap or swipe to answer, with five seconds to undo. A step that can't be undone
needs you to match one fact and hold. Your answer goes back to the computer
running the task, which checks the live app again before it acts. If that check
fails, the run stays paused.

<p align="center">
  <img src="https://raw.githubusercontent.com/OpenAdaptAI/OpenAdapt/main/packages/desktop/docs/assets/mobile-decision/save-dark.png" width="260" alt="OpenAdapt Desktop phone card with synthetic data: Save this?, the field values it will write, and Don't save and Save buttons">
</p>

[docs/DECISION_PORTAL.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/desktop/docs/DECISION_PORTAL.md)
covers pairing, what the phone can see, and how a decision is applied.

## Shadow mode

Shadow mode is off unless you turn it on in **Settings**, after reading a
notice. While it's on, the header and the tray say so. It notices a task you
repeat in your recordings and offers to make a draft from it ("You did this 6
times today."). Its record is an encrypted buffer in the app-data folder,
which isn't synced, cleared with its key at least every 24 hours and whenever
you turn shadow mode off or quit. **Pause** stops it recording, and **Delete
everything and turn off** erases everything it kept in one click. OpenAdapt
never sends shadow mode data off your computer, though backup, sync, and
security software on the computer can still copy local files.
A draft never runs; a person still records the task and admits the automation.
[docs/SHADOW_MODE.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/desktop/docs/SHADOW_MODE.md)
has the details.

## Engine command line

The engine also runs without the app. In a source checkout, put `uv run` in
front of each command. From PyPI, with Python 3.11 or 3.12, install the exact
Flow release this Desktop was built for alongside it. The engine runs only that
release, never another `openadapt-flow` it finds on your `PATH`, and `doctor`
says which one it found:

```bash
pip install openadapt-desktop "openadapt-flow[browser,console]==4.3.0"
openadapt-desktop doctor
```

To run another Flow, such as a source checkout, set
`OPENADAPT_DESKTOP_FLOW_BIN` to its `openadapt-flow` program. `doctor` then
reports it as an unpinned developer override. The installed app ignores this
setting.

| Command | What it does |
| --- | --- |
| `doctor`, `capabilities` | Check dependencies, and which app types (browser, Windows, macOS, Linux, RDP, Citrix) this computer can drive |
| `record`, `list`, `info` | Record a task and inspect recordings |
| `compile`, `qualify`, `replay`, `run` | Compile a recording, fill in its checks from the recording, replay it, or run it with a deployment settings file |
| `scrub`, `review`, `approve`, `dismiss` | Remove personal data from a recording and review it before anything leaves the computer |
| `approver-key setup` | Create the keys that sign your answers to saves in Run it and on the paired phone, and print the command a person runs once to register each one |
| `login`, `credential`, `rotate`, `push`, `report-break` | Sign in to OpenAdapt Cloud, manage the stored sign-in, send a recording or task, or report a stopped run |
| `storage`, `health`, `cleanup`, `config` | Inspect and maintain local storage and settings |
| `upload`, `backends` | Older upload commands. `upload --backend hosted_ingest` runs `push`; upload to your own S3 storage is turned off in this release. |

OpenAdapt doesn't send a recording anywhere unless you choose to send it to
OpenAdapt Cloud with `push`. Backup, sync, and endpoint security software on
the computer can still copy local files.

## Develop

```bash
uv sync --python 3.12 --extra dev --extra build
uv run pytest tests -q
uv run ruff check openadapt_desktop tests scripts
npm run test:ui
```

Recording needs the operating-system permissions that
[openadapt-capture](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/capture) asks
for:

```bash
uv run openadapt-desktop record --task "Inspect capture path"
```

The app and the engine are two processes:

```text
Desktop app (Tauri + React)
        |
        | JSON lines over the engine's stdin and stdout
        v
Python engine (recording, review, sign-in, sync)
        |  ^
        |  | token-protected local socket for openadapt-tray
        |
        | separate process
        v
openadapt-flow: record -> compile -> check -> run -> stop or repair
```

```text
openadapt_desktop/  Python engine: recording, review, sign-in, sync, and the Flow bridge
src-tauri/          Rust shell: starts and restarts the engine, tray socket wiring
src/                React screens and the engine client
scripts/            Build, release, screenshot, and development scripts
tests/              Python unit and end-to-end tests
```

[DESIGN.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/desktop/DESIGN.md)
is a historical design record. Where it disagrees with this file or with
openadapt-flow, this file and openadapt-flow are current.

## Limits

- Lists run one item at a time, as one Flow process per item.
- Each app type needs its own driver. Windows apps run through an agent from
  openadapt-flow on the Windows computer, and Citrix needs the Citrix Workspace
  app. `openadapt-desktop capabilities` says what's missing on your computer.
- **Run it** reads CSV and TSV files, not `.xlsx`.
- **Check without saving** observes the prefilled screen and stops before
  the declared save. It refuses application input, including a prefix that
  needs typing, clicking or navigation. It reports the identity and declared
  preconditions that passed, alongside the declared changes. Web checks attach
  to the already-open signed-in browser. The run evidence uses the usual
  redacted report and stays sealed when the bundle is sealed.
- The separate qualification practice run in **Check it** saves for real,
  so use a test record. Checking without saving does not qualify the task.
- Phone pairing identifies the device, not a named person.

Release status, signing, CI evidence, and data handling for security and IT
reviewers are in
[docs/COMPLIANCE.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/desktop/docs/COMPLIANCE.md).

## Usage stats and update checks

**Anonymous usage stats are on by default.** On first launch Desktop shows a
notice with **Got it**, **Turn off** and **Inspect what's sent**. Change it any
time in **Settings → Usage stats**, which also lists the last 10 events, or run
`openadapt telemetry off`. Turning them off deletes the install ID and the
listed events.

The answer also covers the `openadapt` command, the recorder, the tray and
`openadapt.wrap` on this computer.

While they're on, Desktop reports that something happened: the app opened or
closed, a setup step, a screen or a setting key changed, a permission is on or
off, and a recording, compile, run, check, fix, sign-in or update check started
or ended. Each event carries only:

- a random install id, made on this computer (not your hostname, username,
  or hardware), and a random id for this session
- the version, operating system, processor type, Python version, how it was
  installed, and yes/no facts such as whether it's a CI machine
- fixed words, counts, durations, yes/no answers, and the class name of a known
  error

It never sends screen content, keystrokes, window titles, file paths, task
text, workflow names, item values, setting values, or error messages.
Events go to `https://app.openadapt.ai/api/telemetry/ingest`.
[Usage stats](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/docs/design/telemetry-design.md)
lists every event and every allowed value.

**Update checks are on by default.** Once a day Desktop asks GitHub's public
release list whether a newer `openadapt-desktop-vX.Y.Z` release exists, and
shows a notice with a download link when one does. The request carries no
install id, version, or account. Installing stays manual. Turn it off in
**Settings → Version and updates**.

**Release notes by email are optional and off by default.** The first-launch
notice has a **Get release notes by email** box. Only if you tick it, type an
address, and press **Subscribe** does Desktop post that address to the
website's signup form (`https://openadapt.ai/form.html`, form `newsletter`,
`source=desktop`). Nothing else goes with it, and the address isn't stored on
this computer.

Both choices are saved in the `[privacy]` table of `~/.openadapt/config.toml`.
A policy file from IT wins over everything, and environment variables win over
the saved choice:

| Variable | Effect |
| --- | --- |
| `DO_NOT_TRACK=1` | Usage stats off; the first-launch notice isn't shown |
| `OPENADAPT_TELEMETRY=0` | Same as above |
| `OPENADAPT_TELEMETRY_ENABLED=false` | Same as above |
| `OPENADAPT_TELEMETRY=1`, `OPENADAPT_TELEMETRY_ENABLED=true` | Usage stats on, without the notice |
| `OPENADAPT_WORKSTATION_MODE=workstation-runner` | Usage stats go only to the control plane set for the runner, or to OpenAdapt if none is set. The last two rows don't apply |
| `OPENADAPT_UPDATE_CHECK=false` | Update check off |
| `OPENADAPT_EMAIL_SIGNUP=false` | The release-notes signup sends nothing |
| `OPENADAPT_TELEMETRY_ENDPOINT` | Send usage stats to another HTTPS address |
| `OPENADAPT_POSTHOG_KEY`, `OPENADAPT_POSTHOG_HOST` | Send usage stats to a PostHog project |

For zero egress on managed computers, IT can deploy `policy.toml` with
`usage_stats = "off"` under `[privacy]`. Desktop then shows the switch as
locked. The
[usage stats page](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/docs/design/telemetry-design.md#organizations)
lists the file's path on each system and the full order of rules.

## More documentation

- [The operator screens](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/desktop/docs/OPERATOR_SCREENS.md):
  what each screen calls in the engine and the safety rules it keeps
- [Implementation status](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/desktop/docs/IMPLEMENTATION_STATUS.md),
  area by area
- [Which release to download](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/desktop/RELEASES.md)
- [OpenAdapt documentation](https://docs.openadapt.ai)
- [Get updates](https://openadapt.ai/#updates): release notes and setup tips by email

## License

[MIT](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/desktop/LICENSE)
