# Quickstart capture and timing

- `quickstart.gif`: `openadapt quickstart` start to finish, recorded with
  [VHS](https://github.com/charmbracelet/vhs) from `quickstart.tape`. The
  browser is hidden in the recording; the output is otherwise the real command
  at real speed. Re-record with
  `PATH="$PWD/.venv/bin:$PATH" vhs docs/quickstart/quickstart.tape`.
- `story/`: one real `openadapt quickstart` run as the terminal shows it at
  the end, at 100 and 60 columns (`quickstart-*col.svg`, with PNG copies),
  and the plain output that logs and CI get (`quickstart-plain.svg`).
  Re-record with `python scripts/record_quickstart.py --out
  docs/quickstart/story`. `quickstart.gif` predates the five-step story and
  needs a fresh `vhs` take.
- `inline-screenshot.png`: an earlier third act, which MockMed no longer
  runs, on a terminal that draws images (WezTerm).
- `timing-2026-10-20.json`: the engine tutorial with `--break-it` (what
  the quickstart ran before) against the new quickstart, three rounds each,
  interleaved, from `scripts/quickstart_timing.py`.

## The quickstart on MockMed

```bash
uvx --python 3.12 openadapt@latest quickstart
```

- **Act 1, show it once.** A demonstration in MockMed, a synthetic clinic
  app, compiled into a program.
- **Act 2, run it.** The program on a new note. The save is checked the way a
  careful person checks it: the screen after the save (the form closed, no
  error shown), then the record reopened with the typed note read back under
  its label. The program is compiled from a copy of the demonstration with no
  database snapshots, certified under the `screen-write` policy, and run with
  the on-screen read-back as its only verifier; nothing reads the app's
  database.
- **A save that only looks fine.** The same program on an app that keeps the
  encounter but drops its note, and still says it saved. The screen after
  the save looks right and even shows the note; the reopened record shows 0
  of 1 typed values. OpenAdapt stops, does not mark the save done, and leaves
  the record for a person to check.
- **Act 3, stop it mid-batch, then restart.** A batch of two new notes runs
  in a separate worker process. Each note's run reserves its key in the
  engine's write ledger (`IdempotencyLedger`, in `restart/ledger/` under the
  output folder) before its first action and records the outcome after the
  check. When note 1 is saved and checked, the quickstart stops the
  worker with SIGKILL, before note 2 starts. It then runs the batch again in
  its own process with the same ledger: the replayer finds note 1's key and
  sends no save for it (its report shows an idempotent replay with 0
  actions), and note 2 runs and saves. Last, it reopens each patient's chart
  in a browser and counts the encounters showing the note. That count alone
  would not catch a resend: MockMed's demo save carries a fixed key the app
  de-duplicates on. The evidence that no second save was sent is note 1's
  restart report. Each note has its own copy of the clinic app, as in Act 2,
  because the program reads the first encounter on the chart.
  `--no-restart` skips this act.

## On a real app: `--app openemr`

```bash
openadapt quickstart --app openemr
```

The same three acts on OpenEMR 8.0.0.3, a real open-source EHR, instead of the
bundled MockMed. The default stays MockMed: it needs no Docker and finishes in
about 30 seconds.

- **Needs** Docker (Docker Desktop, or Podman with `DOCKER_HOST` pointed at
  its socket) and a clone of this repository, because the OpenEMR fixture is
  repository-only:

  ```bash
  git clone https://github.com/OpenAdaptAI/OpenAdapt && cd OpenAdapt
  pip install -e . -e packages/flow
  ```

  Without either, the command says which one is missing in one line and exits
  with status 2. It never falls back to MockMed.
- **Setup.** The pinned fixture from `packages/flow/benchmark/openemr_local/`:
  pinned image digests, verified source files, a hashed SQL baseline, loopback
  ports 9741 (HTTP) and 9740 (HTTPS) (set `OPENADAPT_QUICKSTART_OPENEMR_HTTP_PORT`
  and `OPENADAPT_QUICKSTART_OPENEMR_HTTPS_PORT` to move them), and its own Compose project
  (`openadapt-quickstart-openemr`). Its state stays in
  `~/.cache/openadapt/quickstart-openemr`. The first run downloads the images
  if they're missing (about 2.6 GB unpacked), installs OpenEMR, and adds
  synthetic API clients. Later runs reuse the running copy and restore its
  baseline.
- **Act 1, show it once.** The referral as it was demonstrated once in
  OpenEMR: the recorded actions of the certified referral program, the same
  program behind the site's OpenEMR Seals
  (`benchmark/openemr_local/referral_program/`). It was compiled with the
  shared duplicate rule (`apply_referral_rules`) and qualified under
  `clinical-write`.
- **Act 2, run it.** Five synthetic referrals at once, each on its own clerk
  account and browser. Each runs through the certified run path (the Standard
  run gate, then the REST record check) and is read back from OpenEMR's
  database with SQL: "✓ checked in OpenEMR's record".
- **Act 3, a referral that matches a chart.** The quickstart adds an existing chart (Rosa Delgado,
  born 1958-03-27), then runs a referral for a Rosa Delgado born 1958-03-22.
  OpenEMR's duplicate check lists the match, and the program stops before
  saving ("Stopped before saving: possible duplicate"). SQL finds 0 new charts.
- **Finale.** The same Seal card. Every quickstart, in either app, links
  "Real Seals from OpenEMR runs: https://openadapt.ai/seals".

To stop the fixture, run
`docker compose -p openadapt-quickstart-openemr stop`. The next quickstart
starts it again.

The real run is covered by `test_real_openemr_quickstart` (opt in with
`OPENADAPT_REAL_QUICKSTART_OPENEMR=1` on a machine with Docker); CI skips it.
