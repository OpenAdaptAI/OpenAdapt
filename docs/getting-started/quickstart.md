# Run the OpenAdapt quickstart

> **Current product path.** The canonical walkthrough is at
> [docs.openadapt.ai/get-started](https://docs.openadapt.ai/get-started/).

## Run the quickstart

```bash
uvx --python 3.12 openadapt quickstart
```

uv fetches Python 3.12 for the run. On Python 3.11 to 3.14 (3.11 to 3.13
on an Intel Mac, or on Apple Silicon with macOS 13),
`python -m pip install --upgrade openadapt` and then `openadapt quickstart`
do the same.

The command runs against MockMed, a synthetic clinic app, in a hidden browser
on this computer:

1. A script records one task: open a patient, add an encounter, type a note,
   click Save.
2. OpenAdapt compiles the recording into a program.
3. It runs the program on a new note and checks the save the way a careful
   person does: the form closed, no error appeared, and the record reopened
   in the app shows the typed note. It reads the app's screen, not its
   database.
4. It runs the program once more against a demo server that keeps the
   encounter but drops the note, while the app still says it saved. The
   reopened record has no note, so OpenAdapt stops and leaves the record for
   a person to check instead of reporting the save done.
5. It starts a batch of two notes in a separate worker process and stops that
   process with SIGKILL after note 1 is saved and checked. It restarts the
   batch with the same write ledger on disk. The restart finds note 1 in the
   ledger and sends no save for it, then saves note 2. Reopening each chart
   shows each note once.
6. It writes a report per run and signs a receipt on this computer.

The checked runs return `VERIFIED`. The command makes no model or Cloud call.

Inspect the program:

```bash
openadapt flow visualize openadapt-quickstart/bundle --out graph.html
openadapt flow lint openadapt-quickstart/bundle
```

`openadapt flow tutorial` runs the engine's own tutorial on the same app. It
checks the save by reading MockMed's data API, a check the demo server offers
and most customer apps don't. Use it to see that optional check; the screen
check above is the default.

## Run the manual demo lifecycle

The engine command is `openadapt-flow`. The launcher provides the equivalent
two-word form `openadapt flow`. There is no standalone `demo-record` command.

```bash
openadapt flow demo-record --out rec
openadapt flow compile rec --out bundle --name my-task
openadapt flow lint bundle --strict
openadapt flow certify bundle --policy permissive
openadapt flow replay bundle --demo-app --run-dir run
```

The strict lint step returns a nonzero exit code. The bundled manual demo has
an unarmed irreversible click. The permissive certification is only a smoke
gate. The Demo replay returns `COMPLETED_UNVERIFIED`, not `VERIFIED`.

Use `openadapt quickstart` for a first run whose saves are checked. For a
real workflow, add the application boundary, action risks, identity
requirements, effect verifier, fault cases, and deployment policy before
production use.

## Record a workflow

Recording is the same on every surface; only the target differs: `--url`
for a web app, `--window` for a Windows or macOS app window or a local RDP or
Citrix client window. Linux and network RDP record the whole local desktop, so
they take no target.

```bash
openadapt record --backend <web|windows|macos|linux|rdp|citrix> <target> --out rec
```

```bash
# A web app
openadapt record --backend web --url https://your-app.example --out rec
openadapt compile rec --out bundle --name my-workflow
openadapt run --replay bundle --url https://your-app.example --run-dir run

# A desktop app (macOS here; Windows and Citrix take --window too).
# Desktop recording and macOS replay are separate extras.
python -m pip install --upgrade 'openadapt[capture,macos]'
openadapt record --backend macos --window "Your App" --out rec
openadapt compile rec --out bundle --name my-workflow
openadapt run --replay bundle --macos-app "Your App" --run-dir run
```

`--backend` can be left out: with `--url` it records the browser, and without
it records this computer's desktop. Every surface's commands are in
[SURFACES.md](https://github.com/OpenAdaptAI/OpenAdapt/blob/main/packages/flow/docs/SURFACES.md#first-workflow-per-surface).

Password fields and fields declared with `--secret` exclude their values at
record time. Read the
[canonical recording guide](https://docs.openadapt.ai/guides/record-your-app/)
before a real-data demonstration.

## Production qualification

A runnable workflow is not automatically a qualified production workflow. A
qualification binds the exact application, version, environment, input schema,
identity checks, effect checks, policy, and verification rules. A Production
run gate must reject an absent, expired, revoked, or mismatched qualification.
Check the
[live signed Production record](https://docs.openadapt.ai/production-lifecycle.json)
for the current admitted releases.
