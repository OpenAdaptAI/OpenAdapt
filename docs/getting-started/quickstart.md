# Run the OpenAdapt quickstart

> **Current product path.** The canonical walkthrough is at
> [docs.openadapt.ai/get-started](https://docs.openadapt.ai/get-started/).

## Run the verified tutorial

```bash
uvx --python 3.12 openadapt flow tutorial
```

uv fetches Python 3.12 for the run. On Python 3.11 to 3.14 (3.11 to 3.13
on an Intel Mac, or on Apple Silicon with macOS 13),
`python -m pip install --upgrade openadapt` and then `openadapt flow tutorial`
do the same.

The command runs one complete local lifecycle against synthetic MockMed data:

1. It records a demonstrated browser workflow.
2. It compiles the recording into an inspectable bundle.
3. It certifies the bundle with the shipped tutorial policy.
4. It runs the bundle under the Standard profile.
5. It verifies the saved record through a separate read-only interface.
6. It writes a report and a privacy-safe synthetic receipt.

The healthy run returns `VERIFIED`. It makes no model or Cloud call.

Inspect the artifacts:

```bash
openadapt flow visualize <out>/bundle --out graph.html
openadapt flow lint <out>/bundle
```

See what a crash does to a batch:

```bash
openadapt quickstart --out openadapt-quickstart-restart
```

After the tutorial run, the quickstart starts a batch of two notes in a
separate worker process and stops that process with SIGKILL after note 1 is
saved and checked. It restarts the batch with the same write ledger on disk.
The restart finds note 1 in the ledger and sends no save for it, then saves
note 2. Reopening each chart shows each note once.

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

Use `openadapt flow tutorial` for the effect-verified first run.
`openadapt quickstart` shows the crash and restart. For a real workflow, add
the application boundary, action risks, identity requirements, effect verifier,
fault cases, and deployment policy before production use.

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
