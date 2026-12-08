# openadapt-flow

[![Packages CI](https://github.com/OpenAdaptAI/OpenAdapt/actions/workflows/packages.yml/badge.svg)](https://github.com/OpenAdaptAI/OpenAdapt/actions/workflows/packages.yml)
[![PyPI](https://img.shields.io/pypi/v/openadapt-flow)](https://pypi.org/project/openadapt-flow/)
[![Python](https://img.shields.io/pypi/pyversions/openadapt-flow)](https://pypi.org/project/openadapt-flow/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/LICENSE)

A person or an agent shows openadapt-flow a task in a web or desktop app. It
compiles the task into a program that runs locally on your own machine with zero
hosted model calls on healthy runs, verifies each save against the system of
record, and emits an offline-verifiable Ed25519 DSSE receipt (`record/run/v1`).
It is built for repeatable writes that have to be right, such as claims,
referrals, eligibility checks, and invoice posting, with a 100% local
zero-egress option so screenshots and sensitive records stay inside your
perimeter.

```bash
# Watch read-back catch a silent save failure locally (no account or API key):
uvx --python 3.12 openadapt quickstart --break-it

# Expose compiled workflows to Claude Code or any MCP client as one tool:
claude mcp add openadapt -- uvx --python 3.12 openadapt-agent serve
```

Or record, compile, and rehearse a web task directly:

```bash
pip install 'openadapt-flow[browser]'
openadapt-flow record --backend web --url https://your-test-app.example --out rec   # 1. record
openadapt-flow compile rec --out bundle --name my-task                               # 2. compile
openadapt-flow replay bundle --url https://your-test-app.example                     # 3. run
```

A desktop app records the same way, with `--window` as its target:

```bash
pip install 'openadapt-flow[capture,macos]'
openadapt-flow record --backend macos --window "Your App" --out rec
openadapt-flow compile rec --out bundle --name my-task
openadapt-flow replay bundle --macos-app "Your App"
```

Windows, Linux, RDP and Citrix: [SURFACES.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/SURFACES.md#first-workflow-per-surface).

`replay` is a rehearsal that doesn't read the record back. A production run
(`openadapt-flow run`) also checks each save; see
[Try it on your app](#try-it-on-your-app).

Two checks guard the writes. Before a click on a record, the run compares the
text around the target, such as the patient name in that row, with the
recording, and stops if it differs. After a save, a production run reads the
record back through a second channel, such as an API, a read-only SQL query,
or a report export. It reports success only when the record matches what it
entered.

It drives web apps through Playwright; Windows, macOS, and Linux apps through
their accessibility APIs; and remote desktops (RDP, Citrix) through screen pixels.
Agents can call a compiled workflow as one tool over MCP; see
[Give your agent a program, not a mouse](#give-your-agent-a-program-not-a-mouse).

[Proof](https://openadapt.ai/proof) ·
[Pilot](https://openadapt.ai/pilot) ·
[Docs](https://docs.openadapt.ai) ·
[Watch real runs](https://app.openadapt.ai/demo) ·
[Website](https://openadapt.ai) ·
[Discussions](https://github.com/OpenAdaptAI/OpenAdapt/discussions)

## See it run

```bash
uvx --python 3.12 --from 'openadapt-flow[browser]' openadapt-flow demo
```

Without [uv](https://docs.astral.sh/uv/), run
`pip install 'openadapt-flow[browser]'` and then `openadapt-flow demo`. uv
installs the package in about a second when its cache is warm; pip takes 8 to
10 seconds.

The demo runs one recorded task twice against a fake clinic app on your
computer. The first run uses an honest app. The second uses an app that shows
"Encounter saved" and then drops the note. When both runs finish, the demo
opens a page with the two results side by side. It uses your installed Chrome
or Edge. Without either, it downloads Playwright's headless Chromium once
(about 220 MB on disk). Set `OPENADAPT_FLOW_BROWSER` to `chrome`, `msedge`, or
`bundled` to choose. With the
[OpenAdapt launcher](https://github.com/OpenAdaptAI/OpenAdapt) installed,
`openadapt flow demo` runs the same command.

Browser startup requires two advancing animation-frame callbacks before an
application is opened or driven. A new browser is checked on its own blank
page. An attached browser is checked on the explicitly selected page without
navigation, focus changes or DOM changes. If progress or cleanup cannot be
established, startup refuses with `browser_rendering_unavailable` or
`browser_readiness_unavailable`. The probe never closes an attached browser or
its existing pages. This checks startup callback progress; it does not replace
actionability checks or record verification, and an attached page's RAF API
is not a native rendering attestation.

On macOS, most of a first run in a new environment goes to loading OpenCV,
which RapidOCR, the default OCR engine, needs. macOS checks each copy of a
native library the first time it loads, and by default uv gives every new
environment its own copy. Two settings cut this time:

- `UV_LINK_MODE=hardlink` makes uv link packages from its cache instead of
  copying them, so macOS checks each library only once. With it, OpenCV took
  1.2 seconds to load in a second new environment, compared with 12.8 seconds
  without it.
- The `native-ocr` extra with `OPENADAPT_FLOW_OCR=native` reads the screen
  with Apple Vision on macOS or Windows OCR on Windows. A run with it doesn't
  load OpenCV or RapidOCR at all.

```bash
OPENADAPT_FLOW_OCR=native uvx --python 3.12 \
  --from 'openadapt-flow[browser,native-ocr]' openadapt-flow demo
```

`OPENADAPT_FLOW_OCR` takes `auto` (the default), `native`, or `rapidocr`.
`auto` uses RapidOCR on every platform, and Linux always uses RapidOCR. The
native engine is for trying the demo quickly. In the repository's OCR identity
tests, neither engine accepts a wrong patient, but Apple Vision stops correct
runs more often: on a dense table of look-alike patients it halted 442 of 480
correct-patient runs, against 376 for RapidOCR.
Program-predicate proofs record which OCR engine made them, so a proof made
under one engine isn't reused under the other.

![Two runs of the same automation on a fake clinic app. Both final screens show "Encounter saved". The record check found 1 note after run 1, which is marked Done and checked, and 0 notes after run 2, which stopped and asked a person.](https://raw.githubusercontent.com/OpenAdaptAI/OpenAdapt/main/packages/flow/docs/showcase/demo-proof.png)

*Synthetic recording. A screenshot of the page that `openadapt-flow demo`
wrote on 2026-10-09 against the bundled fake clinic app; regenerate it with
[`scripts/make_demo_proof_image.py`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/scripts/make_demo_proof_image.py).*

| | Run 1: normal save | Run 2: save set to fail |
|---|---|---|
| On screen | Encounter saved | Encounter saved |
| The record check found | 1 note | 0 notes |
| openadapt-flow | Done and checked | Stopped and asked a person to check the record, with no retry |

The two final screens are identical, pixel for pixel. Only the record check
tells the runs apart. To watch each stage in the terminal instead, run
`openadapt-flow tutorial`, then `openadapt-flow tutorial --break-it`;
[docs/TUTORIAL.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/TUTORIAL.md) shows the output.
[Watch real runs](https://app.openadapt.ai/demo) to inspect recorded OpenEMR,
Frappe, and openIMIS footage with signed receipts.

## How it compares

| | Playwright codegen | Model-driven agent (browser-use, computer use) | openadapt-flow |
|---|---|---|---|
| Authoring | Record in a browser, then edit and maintain the generated script | Write the task in plain language | Record the task, then declare what each write changes and how to read it back |
| Surfaces | Browsers | Browser or desktop, depending on the agent | Browsers; Windows, macOS, and Linux apps; RDP; Citrix by pixels |
| Model calls per run | None | One for each step | None on a healthy run |
| Median time per run, bundled clinic app | Not measured | 37.5 s | 4.9 s |
| Model cost per run, bundled clinic app | $0 | About $0.27 | $0 |
| When the UI changes | Locators use role, text, or test id, so style and layout changes don't affect them. A renamed label or a removed element makes the step time out, and you edit the script. | The model reads the screen again on every run. In our one dark-theme trial it finished in 87.4 s using 23 of its 25 allowed actions; an earlier trial ran out of actions. | Each step falls back from the recorded element to image, text, and position matching, logs a proposed repair, and stops when nothing matches. In the same dark-theme trial it finished in 9.7 s with 8 repairs. [Tested changes](#when-the-ui-changes) |
| Checks the saved record | Only if you write that check; generated assertions check the page | The model judges success from the screen unless you add a check | Yes, in a production run: reads the record back through a second channel and stops on a mismatch |

The time and cost rows come from one matched comparison on MockMed, the
bundled fake clinic app: 100 compiled runs and 20 agent runs, all scored by the
same OCR check of the final screen
([method](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/benchmark/BENCHMARK.md)). The agent was `claude-sonnet-5` with the
computer-use tool, driving the same browser through screenshots, and cost is
model API usage at list price. That comparison ran on 2026-07-08
with Flow 0.1.0. The Playwright column describes Playwright's documented
behavior: we haven't timed a codegen script on the same task or run one
through our UI-change fixtures.

A newer test on a local OpenEMR copy (14 and 15 Oct 2026, synthetic
referrals) compared compiled replay with a Claude Sonnet agent over 63
new-patient referrals each, in timed warm runs; each saved 62 correctly. Over those correct runs, replay took
29.7 s median from sign-in to saved record, the
agent 36.5 s, so replay was about 19% faster, with no model calls against the
agent's median of about $0.08 per run. A separate database read-back matched
12 of 12 fields on each correct save; engine certification was off, so the
engine labeled these runs finished, not checked. Method:
[openadapt.ai/compare/computer-use-agents](https://openadapt.ai/compare/computer-use-agents);
run data: [benchmark/openemr_referral_timing](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/benchmark/openemr_referral_timing/README.md).
A side-by-side comparison with UiPath, Power
Automate, and browser agents is at
[openadapt.ai/compare](https://openadapt.ai/compare).

## When the UI changes

Each recorded step keeps several kinds of evidence for its target: the DOM
element or accessibility node where the surface has one, an image crop, the
label text, and the target's position relative to nearby landmarks. At replay
the run tries them in that order and uses the first match. A step that
resolves through a fallback is logged as a proposed repair under the run's
`heals/` folder. `--save-healed-to` writes a repaired copy of the bundle for
review; Flow never swaps it in by itself. When nothing matches, the run stops
instead of clicking something plausible. If an irreversible step, such as a
final submit, can only be found by position, the run refuses to click. On a
step with an identity check, the target goes through that check before the
click, however it was found.

These are the changes the tests cover, on MockMed or a synthetic test page.
Except where a row says otherwise, the tests switch off the element locator,
to test the fallbacks that pixel-only surfaces such as Citrix depend on.

| Change | What happened | Evidence |
|---|---|---|
| Dark theme | Finished. No step matched its recorded image, so each was found another way and logged as a repair. The repaired copy then replayed on image matches alone. | [`test_record_compile_replay.py`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/tests/e2e/test_record_compile_replay.py) |
| Two buttons moved | Finished. The moved buttons were found by a whole-screen image or text search and repaired. | Same file |
| Labels renamed (Save to Submit, Open to View) | The renamed buttons were found by position or approximate text, and the repairs recorded the new labels. Flow classes a save as irreversible and refuses an irreversible step it can find only by position, so this run finished only with the save marked reversible. | Same file |
| A pop-up blocks the screen after Save | The expected screen after the save didn't appear, so the run stopped at the save step and named the check that failed. | Same file |
| A look-alike row above the target, or the target row removed | Stopped before the click: the row showed a different patient name. | [`test_perturbation.py`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/tests/e2e/test_perturbation.py) |
| Targets moved, relabeled, and re-themed, with their DOM ids unchanged (element locator on) | The element locator found 15 of 15. Image, text, and position matching alone found 0 of 15. | [`benchmark/structural_action/`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/benchmark/structural_action/STRUCTURAL_ACTION.md) |
| Remote desktop redrawn at 125%, 150% or 175% display scaling, or with ClearType switched | The run fitted one scale from the recorded labels and continued on a view resampled to the recorded geometry. On in-process renderings of the RDP and canvas kiosks, 17 of 24 healthy runs finished, up from 3, and all 24 runs where the record switched before Save stopped with nothing saved. Record IDs with 1/l or 0/O (the RDP fixture's `MRN A1001`) still stopped at the identity check at every render but the recorded one: that workflow always opens the recorded record, and the kiosk has no selectable text for the copy look. | [`benchmark/pixel_scale/`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/benchmark/pixel_scale/README.md), [`test_pixel_scale_replay.py`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/tests/test_pixel_scale_replay.py) |
| Browser zoom, display scaling, font size, or font family changed | In the browser, zoom, scaling, and font-size changes stopped the run at the first step. In a 21-point sweep there were no wrong actions and no crashes; only the recorded settings and two serif font swaps finished, and a monospace font stopped at the identity check. With the element locator on, four of these changes produced no wrong writes. | [`benchmark/cosmetic_drift/`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/benchmark/cosmetic_drift/COSMETIC_DRIFT.md), [`test_structural_action.py`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/tests/e2e/test_structural_action.py) |

![One recording replayed on two UIs. Left: the theme it was recorded on. Right: a dark theme it had never seen, where each step resolves through text or position matching.](https://raw.githubusercontent.com/OpenAdaptAI/OpenAdapt/main/packages/flow/docs/showcase/demo.gif)

Left: the UI the task was recorded on. Right: a dark theme the recording never
saw. Neither run makes a model call. The run artifacts are in
[`docs/showcase/`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/flow/docs/showcase), and the order of fallbacks is in
[docs/RESOLUTION_LADDER.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/RESOLUTION_LADDER.md).

## Try it on your app

Record the task against a test copy of your web app, compile it, and replay
it. An agent can drive the recording through the authoring tools in a
browser, in macOS, Linux, and native Windows apps, and through the RDP and Citrix backends. On
Windows the agent's input goes through the same synthetic-input path that
replay uses. On RDP and Citrix the agent works from the client
window's pixels and keys, as a person would. The recording says whether an
agent or a person did each step, and a person accepts the result. With
several recordings of the same task, `induce` finds which values
change, which steps repeat and which are optional, or refuses if they
disagree.

```bash
pip install 'openadapt-flow[browser]'
openadapt-flow record --backend web --url https://your-test-app.example --out rec
openadapt-flow compile rec --out bundle --name my-task
openadapt-flow lint bundle
openadapt-flow replay bundle --url https://your-test-app.example
```

The same path from Python:

```python
from openadapt_flow import api

url = "https://your-test-app.example"
rec = api.record(url, out="rec")  # do the task, then close the browser
bundle = api.compile(rec, out="bundle", name="my-task", accept_params=["note"])
report = api.replay(bundle, url, params={"note": "Follow-up in 2 weeks"})
print(report.transaction_outcome)  # COMPLETED_UNVERIFIED: a rehearsal
```

`accept_params` names the field-label proposals to turn into parameters (see
`bundle/param_proposals.json`); unlisted ones stay recorded constants.

Python 3.11 to 3.14 are supported. Python 3.13 and 3.14 read the screen with
rapidocr 3.8.4 instead of rapidocr-onnxruntime 1.4.4, the engine Flow's
identity measurements used. It loads the same PP-OCRv4 model files, but its
code around them differs and can split text into boxes, or order cells,
differently. Rerun on one Mac with each engine, the OCR-based identity
studies gave the same results, including 0 wrong rows accepted in all 480
dense-surface trials
([benchmark/dense_surface/RAPIDOCR3_PY313.md](benchmark/dense_surface/RAPIDOCR3_PY313.md)).
Those are synthetic rendered tables; on a real app's fonts the two engines
can still read differently. On Windows
`cmd.exe`, use double quotes: `pip install "openadapt-flow[browser]"`.

`lint` lists what the bundle still needs, such as a record check for a write. It exits 1 only for an `error`; a fresh recording usually has a few
warnings. `replay` is a rehearsal: it runs the steps but doesn't read the
record back. It ends `COMPLETED_UNVERIFIED` (finished, not checked) and exits
0, so exit 0 from `replay` doesn't mean the save was confirmed.

To have OpenAdapt set up a workflow with your team, start at
[openadapt.ai](https://openadapt.ai).

### Add the record check

A production run reports success only after it reads back every write it
declared. Each workflow needs two things:

1. A description of what each write changes. `openadapt-flow
   scaffold-verifier rec` builds it from the app's own reads: after a save,
   the app usually reads the record back to show it, and that read, in the
   captured network traffic or a read-only database, becomes the check. The
   command tries to break the check before a person reviews it
   ([docs/EFFECT_KIT.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/EFFECT_KIT.md#a-record-check-built-from-the-apps-own-reads-scaffold-verifier)).
   When it finds no such read, the draft it writes checks nothing until a
   person edits it.
2. A graded read-back check, stamped on `report.json` and the receipt as
   `same_screen`, `reopened`, `separate_session`, or `system_of_record`
   ([`READBACK_LADDER.md`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/READBACK_LADDER.md)).
   A database connection or API isn't required:
   - **On the screen by default (`same_screen` or `reopened`):** checks
     expected field values in bounded regions on the current view (including
     in-place field or grid edits with no separate post-save screen, and
     non-idempotent UIs where reloading is unsafe), or after reopening the
     record in the same session when demonstrated. Accepted by `--profile
     standard` unless `minimum_readback` sets a higher floor.
   - **Independent session or system of record (`separate_session` or
     `system_of_record`):** opens the record in a separate read-only session
     ([`ui_readback`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/EFFECT_KIT.md#separate-session-ui-read-back-ui_readback)
     or `fresh_session`), or reads a REST, FHIR, GraphQL, SQL, or file store
     configured once in `deploy.yaml`. Required by `--profile regulated`.
   See [docs/EFFECT_KIT.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/EFFECT_KIT.md).

An unchecked step never counts as verified. When a save's check is missing,
refuted, unreadable, or below the active profile or workflow floor, Flow stops
or marks the run `COMPLETED_UNVERIFIED` so a person reviews the record.

```bash
python -m openadapt_flow.cli_config init bundle --out deploy.yaml
# Fill in every path listed under `unresolved`; no secrets in the file.
openadapt-flow certify bundle --config deploy.yaml
openadapt-flow run bundle --profile standard --config deploy.yaml
```

`init` writes the execution surface (`backend.kind` and its URL or app) from the
bundle. `run --profile standard` refuses to start without one, because there is
no implicit browser default in production; with a hand-written config, set
`backend.kind` or pass `--backend`.

`certify` checks the bundle against a policy. `clinical-write` is the strict
built-in policy, `record-write` asks for the same evidence for a system of
record that is not clinical (claims or back-office, say), and `permissive` is
a smoke check. A new recording usually
fails `clinical-write` until its contracts are complete; `lint` lists the
gaps. `run --profile standard` checks the policy again, replays, and reads the
record back.

### Exit codes

| Command | Exit 0 | Exit 1 | Exit 2 |
|---|---|---|---|
| `demo` | Run 1 was done and checked, and run 2 stopped | The pair didn't show that difference | The demo couldn't start, a stage lacked evidence, or a usage error |
| `replay` | The steps finished, not checked | The run didn't finish, or an input couldn't be used | Refused before acting (for example, a program recorded on another surface), or a usage error |
| `run --profile standard` | `VERIFIED`: done and checked | Any other ending | Refused before acting, or a usage error |
| `certify` | Passes the policy | No policy given, or it couldn't load | Fails the policy, or a usage error |
| `lint` | No `error` gap (with `--strict`, no warnings either) | A gap at the threshold | Usage error |

For anything a script acts on, read `transaction_outcome` in `report.json`.
Only `VERIFIED` is a checked save, and only `HALTED_BEFORE_EFFECT`,
`REJECTED_POLICY`, `CANCELED`, and `FAILED_PLATFORM` prove nothing was
written. `RECONCILIATION_REQUIRED` means a person checks the record before
anything is retried.

## Surfaces

Install the extras for the surface that records and replays the workflow:

| Surface | Install |
|---|---|
| Browser | `pip install 'openadapt-flow[browser]'` |
| Native Windows | `pip install "openadapt-flow[capture,windows]"` |
| Native macOS | `pip install 'openadapt-flow[capture,macos]'` |
| Native Linux | `pip install 'openadapt-flow[capture,linux]'`, plus the AT-SPI packages in [`docs/desktop/LINUX_NATIVE.md`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/desktop/LINUX_NATIVE.md) |
| Network RDP | Install `openadapt-flow[capture]` in the recorded session and `openadapt-flow[rdp]` on the runner |
| Local RDP or Citrix client window | On macOS: `pip install 'openadapt-flow[capture,macos]'`. On Windows: `pip install "openadapt-flow[capture,windows]"` |

[docs/SURFACES.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/SURFACES.md) has the record and replay commands for
each surface, and [docs/PRODUCT_STATUS.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/PRODUCT_STATUS.md) lists the
evidence for each one. A bundle is bound to the surface it was recorded on.

A bundle can span several surfaces: popups and tabs a web app opens, and
other windows the work moves to, such as a native app or a remote desktop.
Record it in one session and switch windows as you normally do:

```bash
openadapt-flow record --url https://portal.example --surface chart=linux:Chart --out rec
```

Each change of window becomes an identity-checked switch step, and an action
in a window you did not declare stops the recording. See
[docs/MULTI_SURFACE.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/MULTI_SURFACE.md). Separately recorded bundles
can also be chained with `openadapt-flow compose`. Each child starts only
after the one before it ends with a checked save, unless you allow a
specific stop with `--allow-halt`.

## Give your agent a program, not a mouse

Instead of sending screenshots to a model and clicking, your agent calls a
compiled workflow as one tool and gets back an outcome. The
[openadapt-agent](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/agent) package
serves bundles to an MCP client over stdio and writes Agent Skills:

```bash
pip install openadapt-agent
openadapt-agent serve --mode production --bundles ./bundles
openadapt-agent emit-skill ./bundle --out ~/.claude/skills
```

Leave out `--mode production` to let the client list workflows without
starting them. For a networked service with signed results, use `serve-execute`:

```bash
pip install 'openadapt-flow[execute]'
openadapt-flow serve-execute --port 8787 --seed-mockmed
```

This starts a local HTTP server on loopback. It speaks MCP at `POST /mcp`,
with tools to start a run (`create_execution`), poll it (`get_execution`), and
fetch its signed result (`get_execution_receipt`). The same operations are
available as plain HTTP under `/v1/executions`, and requests carry the bearer
token the server generates on first start. The server runs only bundles
registered in its data directory, each pinned by its digest, and runs them
under the standard profile, so the result says whether the record check
passed. `--seed-mockmed` registers two simulated MockMed workflows, an honest
app and one that drops the save, which return results without opening a
browser.

Results about MockMed, a synthetic app, are signed with the worker's demo key,
not its own key. That covers the seeded workflows and any bundle the worker
replays in process on its bundled demo app. `GET /health` names the worker's
key as `issuer_key_fingerprint` and the demo key as `demo_key_fingerprint`. A
client that pins `issuer_key_fingerprint` refuses a demo seal, and the seal
page and the `X-OpenAdapt-Demo` header say it was a synthetic demo app.

`openadapt-flow emit-mcp bundle --out server.py` writes a standalone MCP
server for one bundle. Web and desktop tools use the same governed `run` CLI.
Start the server with `--config deploy.yaml --profile standard
--qualification-authority-file authority.json`; the deployment supplies the
target and read-back. Per-call URL overrides refuse. Existing qualification,
policy and approval checks still apply.

The adapter's outer result is `REFUSED` before launch or `UNCERTAIN` after a
launch attempt. It never asserts production eligibility from an unauthenticated
report. Fresh bound local runtime claims are labelled separately. See the
[governed tool observation contract](docs/MCP_GOVERNED_TOOLS.md) for the supported
producer modes and the report-authentication prerequisite.

### From Claude Code

[`examples/claude-code-demo`](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/flow/examples/claude-code-demo) records one form fill
in a small expenses app backed by SQLite, compiles it, and serves it to Claude
Code over MCP with
[openadapt-agent](https://github.com/OpenAdaptAI/OpenAdapt/tree/main/packages/agent). Claude Code
passes a description and an amount. OpenAdapt fills in the form with no model
calls, then reads the `expenses` table itself. The tool returns `success` only
when exactly one new row with those values is there. If the app shows "Expense
saved." without writing the row, the tool returns `halt`.

![Claude Code adds an expense through the compiled workflow, then the new row is read from SQLite](https://raw.githubusercontent.com/OpenAdaptAI/OpenAdapt/main/packages/flow/examples/claude-code-demo/demo.gif)

```bash
examples/claude-code-demo/demo.sh   # install, start the app, record, compile
cd examples/claude-code-demo
claude --mcp-config mcp.json        # then ask: Add an 18.75 expense for parking
```


## What runs where

Recording, compiling, replaying, and production runs all happen on your
machine. A healthy run makes no calls to a hosted AI model, and model-assisted target finding
is off unless you turn it on in the CLI or deployment config. That isn't the
same as no network: the app you drive and the record check still talk to
their own services.

For regulated data, the `privacy` extra scrubs PHI from the shareable report
and the console logs:

```bash
pip install 'openadapt-flow[privacy]' && python -m spacy download en_core_web_sm
export OPENADAPT_FLOW_SCRUB=on
```

The bundle and `report.json` keep literal identifiers, because the identity
check and the audit trail need them ([docs/PRIVACY.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/PRIVACY.md)). With
`OPENADAPT_BUNDLE_KEY` set, `openadapt-flow seal ./bundle --out ./bundle-sealed`
encrypts every bundle file that can hold patient data with AES-256-GCM, binds
the whole file set to one sealed index, and refuses a file it doesn't know.
Runs of a sealed bundle write an encrypted run directory, and web recordings
are encrypted from the first frame (`OPENADAPT_RECORDING_KEY`, or the bundle
key). Data in memory, the app's own storage, file names and sizes, and desktop
recordings are not encrypted; the source bundle you sealed is still plaintext,
so treat it as PHI ([docs/phi_at_rest.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/phi_at_rest.md)).

OpenAdapt Cloud at `app.openadapt.ai` is an optional hosted control plane for
browser workflows. Desktop and Citrix runs are self-hosted
([docs/HOSTED.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/HOSTED.md)).

## When it fits

- The same entry repeats in an app with no API for the task. If the app has
  an API, call the API.
- Observable evidence can be checked after each write: on the current screen
  by default (including in-place edits and UIs that cannot reload), or via a
  reopened view, a separate read-only session, or a read-only API, database
  view, FHIR endpoint, or exported file when available, with the exact check
  level stamped on the receipt. The record check covers whatever fields that
  path reads. In a fault test with injected bad
  writes, a screen-only check passed 54 of the 72 runs that left the record
  wrong, one API read passed 9, and a read of every table passed none. The
  test database is SQLite with two record tables. Separately, 9 of the 18
  correct saves stopped in every arm, when the save's answer timed out and
  the write step halted before any read-back ran
  ([`EFFECT_E2E.md`](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/benchmark/effect_e2e/EFFECT_E2E.md)).
- On pixel surfaces, the identity check takes extra looks before it stops on
  a look-alike record ID: false stops on a dense record list fell from 232 to
  24 of 288 with 0 wrong-record accepts
  ([IDENTITY_LOOKS.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/benchmark/identity_looks/IDENTITY_LOOKS.md)). A change
  in display scaling (125% to 175%) or ClearType doesn't stop a run by
  itself; a run stops when the record can't be confirmed at the new scale
  ([benchmark/pixel_scale](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/benchmark/pixel_scale/README.md)).
- After a stop, the run report lists each change made before it, and undo
  steps declared in the workflow reverse them once a person approves
  ([AFTER_A_STOP.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/AFTER_A_STOP.md)).

The MockMed comparison above is from July 2026 (Flow 0.1.0, 20 agent runs);
the OpenEMR numbers are from October 2026 on a local test copy with synthetic
patients. The systems each result ran on, and the boundary of every claim:
[docs/LIMITS.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/LIMITS.md).

## More documentation

- [Qualify a workflow](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/QUALIFY_A_WORKFLOW.md): `openadapt-flow qualify`
  runs a bundle against the normal case and deliberate faults, reads the write
  back from the system of record, and certifies it under a policy. Qualify
  and certify are defined in the [glossary](https://docs.openadapt.ai/reference/glossary/#qualify).
  [docs/QUALIFICATION_TERMS.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/QUALIFICATION_TERMS.md) has the fault
  cases, what gets signed, and the policy rules.
- [Production setup](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/PRODUCTION.md): qualifying a bundle from its
  recording, policies, multi-step processes, signed results, and release
  status.
- [docs/CAPABILITIES.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/CAPABILITIES.md): workflow programs with branches
  and loops, `for-each` over a worklist, `induce` from several recordings,
  durable checkpoint and resume, and Agent Skill output.
- [Recording on Windows, RDP and Citrix](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/RECORDING_ON_WINDOWS_RDP_CITRIX.md):
  how a person or an agent shows a task in a native Windows app or a remote
  session, the Windows agent server, and the token.
- [docs/BENCHMARKS.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/BENCHMARKS.md): every benchmark, with method and
  caveats.
- [Fleet drift patches](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/FLEET_DRIFT_PATCHES.md): opted-in installs that
  automate the same application share signed repairs for the same UI change,
  moved as files or through a local reference hub.
  Each tenant tests a patch on its own cases before it is used.
- [docs/REWARD_WORKER.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/REWARD_WORKER.md): `serve-reward` scores a
  model's training episode by reading the record after it ends.
- [docs.openadapt.ai](https://docs.openadapt.ai): the full documentation set.

## Development

```bash
git clone https://github.com/OpenAdaptAI/OpenAdapt && cd OpenAdapt/packages/flow
pip install -e '.[dev]'
python -m playwright install chromium  # optional browser pre-provisioning
pytest -q
```

On Linux, Flow checks the Chromium host libraries before an automatic browser
download. A minimal host may need a one-time system-library install. Flow stops
before the download and prints a command for the exact Python environment that
runs it.

Contributions are welcome; see [CONTRIBUTING.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/CONTRIBUTING.md), which also
suggests first contributions.

The demo GIF is generated from real run artifacts by
`scripts/make_demo_gif.py`. The proof image at the top of this page comes from
a real `openadapt-flow demo` run through `scripts/make_demo_proof_image.py`.

## License

OpenAdapt-authored package code is licensed under the [MIT License](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/LICENSE).

The openIMIS and OpenEMR reference environments fetch their third-party
configuration (`AGPL-3.0-only` and `GPL-3.0`) from upstream at run time,
pinned by commit and SHA-256. None of it is stored in this repository; see the
[third-party notice](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/THIRD_PARTY_NOTICES.md).

Published PyPI wheels and source distributions exclude the openIMIS benchmark
surface and stay within the declared MIT package boundary.
