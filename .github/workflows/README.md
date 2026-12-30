# CI tiers

The org is on GitHub's free Actions plan: 20 concurrent jobs, 5 of them
macOS. Every pull request and every queue group competes for those runners.
To keep pull requests fast, CI runs in three tiers:

- **PR tier** (`pull_request`): one required check, `ci` (ci.yml), that
  finishes in under ten minutes. ci.yml calls packages.yml and main.yml on
  this tier: lint, the oldest-Python syntax check, and the Linux tests of the
  packages a change touches, on Python 3.12. Flow's unit shards leave out the
  slow tests listed in `packages/flow/tests/nightly_only.txt`. Those are tests
  over about 5 s on CI, except the realism tests that guard safety, which stay.
  Entries marked `live ` (live browser sessions whose timing a busy runner
  cannot hold) are also left out on main and run only in the nightly run.
  Flow's critical tests run in two parallel steps, end-to-end and unit. A smoke test
  (`scripts/ci/smoke.py`) installs every package from its lock, imports it
  and runs its command with `--help`, whatever changed. The checkout is the
  pull request merged with main, so this tier tests the change on top of main.
- **Queue tier** (`merge_group`), when the merge queue is on (ruleset
  25486718; it is off as of 2026-10-25, so a pull request merges once its
  PR-tier checks pass and the PR tier is the only gate before main): a lean re-check of the group on top of the
  newest main. It runs the five required checks and a cheap but meaningful
  set: Flow lint and the critical golden path (VERIFIED, zero model calls),
  each touched package's Linux suite, and Desktop's frontend and Linux
  Python tests. It skips what the pull request already passed and what only
  differs by platform: Flow's unit shards, the Linux sidecar, macOS,
  Windows, older Pythons and the native installers.
- **Post-merge tier** (`push` to `main`, `workflow_dispatch`, schedules):
  everything. That covers Flow's unit shards, macOS and Windows jobs, older
  Python versions, the native installers and the macOS Intel audit. A failure
  here lands on main, so fix or revert it at once. `desktop-release.yml`
  starts only from a passing push-to-main Packages run whose desktop jobs
  (including the native installers) ran, so no Desktop release ships without
  this tier.

- **Nightly** (`nightly.yml`, daily at 07:23 UTC and on dispatch): calls
  Packages (with the Desktop test and build workflows) and the launcher CI as
  a scheduled run, so every package's full suite runs against main on every
  platform its CI covers, whatever changed. Flow's unit shards also run all
  of `tests/e2e` there; pull requests and main run the end-to-end tests
  `flow-critical` names. The merge queue's push and a pull
  request run only the packages a change touches; this catches a package
  nobody touched breaking on main. When a job fails, the run opens the
  `main is red` issue (label `main-is-red`), or updates it if one is open. A
  passing run closes it. The nightly run is not a required check.

**Drafts run nothing.** Every job in a workflow that runs on pull requests
checks `github.event.pull_request.draft != true`, and `ready_for_review` is a
trigger, so marking a draft ready starts CI. `ci` fails on a draft
with "draft PR: CI runs when marked ready for review", so a draft never shows
a stale green. A draft can't merge anyway.

Nothing that used to run before merge was dropped: every job or test removed
from the PR and queue tiers runs in the post-merge tier and nightly.

## Required checks

`ci` is the check a pull request needs, with `gitleaks` and
`dependency-review`:

| Check | Workflow | On a PR | In the queue |
|---|---|---|---|
| `ci` | ci.yml | runs; fails on a draft | runs |
| `gitleaks` | secret-scan.yml | runs | runs |
| `dependency-review` | dependency-review.yml | runs | runs |

The `ci` job needs Packages, the launcher CI and the smoke test. It fails
unless each one passed. When all three passed it is skipped instead of run:
GitHub counts a skipped required check as passing, so a green run doesn't
wait for a runner just to report. On 2026-11-03 these reporter jobs did no
work but each waited 15 to 30 minutes for a runner. The two legacy names
below follow the same rule. Inside Packages, `packages-gate` still requires every
job the change selects to run and pass, except on a tier where that job
doesn't run:

- Post-merge-only jobs (`capture-macos`, `capture-windows`,
  `flow-native-census`) may be skipped on a pull request and in the queue,
  and must run and pass on main and on dispatch.
- `flow-unit` may be skipped in the queue only.
- `desktop-release-intent` runs on pull requests only.

packages.yml and main.yml no longer trigger on pull requests or the merge
queue themselves. ci.yml calls them, so each job runs once per pull request.

**Switching branch protection.** Until branch protection names `ci`, ci.yml
also reports the two old required names, `run-ci (ubuntu-latest, 3.12)` and
`packages-gate`, by the same rule as `ci`. CodeQL keeps reporting
`Analyze (python)` from codeql.yml, as a non-required check after the
switch. An admin switches it with:

```bash
gh api -X PATCH repos/OpenAdaptAI/OpenAdapt/branches/main/protection/required_status_checks --input - <<'EOF'
{"strict": false, "checks": [{"context": "ci", "app_id": 15368}, {"context": "gitleaks", "app_id": 15368}, {"context": "dependency-review", "app_id": 15368}]}
EOF
```

Then remove the `legacy-run-ci` and `legacy-packages-gate` jobs from ci.yml.
App 15368 is GitHub Actions, the app the current checks are pinned to.

## Review verdict

review-verdict.yml publishes a commit status named `review-verdict`. It
reads the Claude, Codex, Grok and Gemini review comments, so a pull request can't merge
over an open REQUEST CHANGES the way #2769 did.

- A pull request that changes no path in `.github/agent-safety-manifest.json`
  passes with "no protected paths". The manifest is the one list of
  protected paths. It covers the verifier, receipts and seals, replay and
  commit confirmation, `wrap_sdk.py`, the transducer, `packages/kernel/**`
  and the required-check, release and token-writing workflows.
- Otherwise the newest review from an account in `.github/review-verdict.json`,
  with a `From:` line naming one of the four reviewers, must name the current head in
  its `Reviewed-Head:` line and say exactly `APPROVE`. A conditional approval,
  BLOCK, REQUEST CHANGES, a stale head or no review fails.
- A REQUEST CHANGES that still covers the head stands until the same
  reviewer approves, or until any reviewer approves a newer head SHA.
  Another reviewer's APPROVE of the same SHA doesn't clear it.
- An `Author-Vendor:` line in the pull request body drops that vendor's own
  reviews. Review rounds are capped at two; after that a blocker needs
  external evidence (`docs/maintainers/review-verdict-rollout.md`).
- A review stays current across merges from main when each merge is clean
  and the pull request's own diff is unchanged.
- In the merge queue the check re-reads the comments for every queued pull
  request, so a REQUEST CHANGES posted after queueing stops the merge.

The full rule is in the docstring of `scripts/ci/review_verdict.py`, and
the tests are in `tests/test_review_verdict.py`. The job runs on pull request
pushes, on comments that contain `Reviewed-Head`, on pull request reviews
and in the merge queue. It always runs the script from `main`. To re-check a
pull request by hand, for example a fork's, run the workflow with its number:

```bash
gh workflow run review-verdict.yml --repo OpenAdaptAI/OpenAdapt -f pull_request=<number>
```

Until an admin adds `review-verdict` to the required checks, it reports but
doesn't block. The steps are in `docs/maintainers/review-verdict-rollout.md`.
protected-safety-review.yml stays manual-only. Both read the same manifest.
`review-verdict` applies its author-vendor rule only when the pull request
body has an `Author-Vendor:` line; the old workflow also read the vendor from
the branch prefix.

## Jobs by tier

| Workflow | Job | PR tier | Queue tier | Post-merge tier |
|---|---|---|---|---|
| main.yml | `run-ci` | ubuntu-latest, Python 3.12 | ubuntu-latest, Python 3.12 | ubuntu-latest, Python 3.11 and 3.12, and macos-latest, Python 3.12; nightly and dispatch add macOS 3.11 |
| main.yml | `unsupported-python-guard` | no | no | Python 3.15 (prerelease) |
| packages.yml | `types` | Python 3.12 | Python 3.12 | Python 3.11 and 3.12 |
| packages.yml | `agent` | Python 3.12 | Python 3.12 | Python 3.11 to 3.14 |
| packages.yml | `verify-clean-install` | Python 3.12 | Python 3.12 | Python 3.11 and 3.12 |
| packages.yml | `flow-lint`, `flow-critical`, `flow-onprem-offline` | yes | yes | yes |
| ci.yml | `smoke` (with the file-size ratchet against the base and the generated-page check), `ci` | yes | yes | no |
| packages.yml | `flow-unit` | 4 shards packed by measured time, fast lane (without `nightly_only.txt`) | 4 shards | 4 shards, without the `live ` entries (nightly runs them) |
| packages.yml | `flow-default-at-rest` (4 shards under the encrypted default; core at-rest tests stay in `flow-unit` shard 1 on PRs) | no | no | yes, without `tests/e2e` |
| packages.yml | `flow-native-census` | no | no | Windows and macOS |
| packages.yml | `flow-new-python` (OCR, vision and identity tests, browser tutorial) | no | no | Python 3.13 and 3.14 |
| packages.yml | `capture-linux` | Python 3.12 | Python 3.12 | Python 3.11 (ubuntu-22.04), 3.12 |
| packages.yml | `capture-macos`, `capture-windows` | no | no | yes |
| packages.yml | `capture-contract`, `capture-core-record` | yes | yes | yes |
| packages.yml | `privacy` | Python 3.12 | Python 3.12 | Python 3.11 and 3.12 |
| packages.yml | `privacy-presidio`, `privacy-contract` | yes | yes | yes |
| packages.yml | `tray` | Linux, Python 3.12 | Linux, Python 3.12 | Linux 3.11 and 3.12, macOS and Windows 3.12 |
| packages.yml | `tray-contract`, `tray-desktop-ipc`, `program-graph`, `install-weight` | yes | yes | yes |
| packages.yml | `desktop-release-intent` | yes | no | no |
| desktop-test.yml | `test-python` | ubuntu-latest, Python 3.12 | ubuntu-latest, Python 3.12 | Linux, macOS and Windows, Python 3.11 and 3.12 |
| desktop-test.yml | `release-intent-tests` | ubuntu-latest, Python 3.12 | ubuntu-latest, Python 3.12 | Linux, macOS and Windows, Python 3.11 and 3.12 |
| desktop-test.yml | `qualification-contract` | yes | yes | yes |
| desktop-build.yml | `frontend`, `python-distribution` | yes | yes | yes |
| desktop-build.yml | `python-sidecar` | ubuntu-22.04 | no | Linux, macOS 15 arm64 and Windows |
| desktop-build.yml | `native-installers` | no | no | macOS arm64, macOS Intel, Windows, Linux bundles |
| desktop-dependency-audit.yml | `python`, `npm`, `rust` | when Desktop changes | no | when Desktop changes, and weekly |
| desktop-dependency-audit.yml | `python-macos-intel` | no | no | when Desktop changes, and weekly |
| desktop-replay.yml | `replay` (Patient Notes through WindowsBackend, judged from SQLite), `freerdp` (FreeRDP transport round trip over a loopback RDP session), `check-it-gtk` | when Flow or the Windows path changes, not on drafts; not required | no | nightly |
| flow-mcp-compat.yml | `flow-mcp-compat` (MCP SDK 1.28.0 and 2.3.0) | when MCP-facing Flow code, its tests or the pinned requirements change, not on drafts; not required | no | every push to main that changes Flow, Types or `scripts/ci` |
| parity-ci.yml | `parity` (tests, lint and types for `packages/parity` and `benchmarks/insurance_mga_legacy`, and the known-answer compare gate) | when either folder or the workflow changes, not on drafts; not required | no | every push to main that changes them |
| tutorial-digests.yml | `digest` (the quickstart twice on ubuntu-24.04, windows-latest and macos-latest; fails if a platform's two bundle digests differ; reports each digest for Cloud's `RECEIPT_GALLERY_SAMPLE_BUNDLE_DIGESTS`) | when the workflow itself changes; not required | no | on dispatch, for each release that changes the tutorial, the compiler or rendering |
| apt-install-selftest.yml | `fallback`, `warm-cache`, `playwright-deps`, `total-outage` | when `.github/actions/apt-install` changes; not required | no | no |
| apt-cache-seed.yml | `seed` (one per cached Ubuntu package set) | no | no | daily, and when the action changes |
| codeql.yml | `Analyze` (Python, JavaScript/TypeScript, Rust) | per changed language | per changed language | all languages on main (one analysis at a time, newest waiting push wins) and weekly |
| secret-scan.yml, dependency-review.yml, platform-manifest.yml | all | yes | yes | yes |
| docs.yml, link-check.yml (internal), production-lifecycle.yml, release-health.yml (self-test) | all | yes | no | main only |
| refresh-generated.yml | `refresh` (opens a draft pull request that regenerates CAPABILITIES.md and llms-full.txt) | no | no | when their sources change on main, daily, and on dispatch |

## Generated pages

CAPABILITIES.md and llms-full.txt are generated, and nearly every pull request
changes their sources. When each pull request regenerated them, every merge
made the other open pull requests conflict. Now a pull request edits only the
sources (a row file under `capabilities/`, a command file, README.md, ...),
and `refresh-generated.yml` regenerates both pages after the change lands. It
opens a draft pull request from `bot/refresh-generated-<sha>-<run>` and closes the
one it replaces; it never pushes to main. GitHub starts no workflows for a
pull request the workflow token opens, so the pull request is a draft, and
marking it ready runs CI. On a pull request, the smoke job's
`build_capabilities.py --check-pr HEAD^1` fails only a hand edit of a page (a
page that matches neither its sources nor the base), since the refresh would
drop it. Main can trail its sources until the refresh merges; nothing strict
runs on main or nightly, so a pending refresh never turns main red.

Ubuntu package callers use the composite at the immutable
`OpenAdaptAI/OpenAdapt/.github/actions/apt-install@94f724c7dc0b0995a7108b7b99bbb53f0749cb68`.
This keeps infrastructure helper bytes available when a workflow checks out an
older PR or release tag. The helper resolves its own script through
`GITHUB_ACTION_PATH`; the subject checkout still supplies the requested
Playwright lock and working directory. The self-test intentionally uses the
checked-out helper so future helper changes are tested before updating the pin.

Bounded commands run their deadline inside the privilege boundary, including
privileged package-manager children. Failures retain the observed index/download
phase instead of labelling every nonzero command a mirror outage.

The helper installs cached `.deb` files with no `apt-get update` and no network, and goes to a
mirror only for packages the cache lacks, falling back from the runner's
default mirror to archive.ubuntu.com and then mirrors.ubuntu.com. The daily
`apt-cache-seed.yml` keeps the caches warm from main, which every pull request
can read. Release workflows turn the cache off.

packages.yml jobs run only for the packages a change touches. The `scope` job
decides from the PR diff, the queue group's diff against its base commit, or
the push's diff against the previous main.

Flow's unit shards run `pytest -n logical --dist loadfile`: one xdist worker
per vCPU (four on ubuntu-latest; `-n auto` counted physical cores and started
two), one test file per worker at a time, each worker with its own
`--basetemp` directory. `scripts/ci/flow_shards.py` packs the files into
shards by their run time in `scripts/ci/flow_test_durations.json`, longest
first, so the shards end together. A file with no recorded time counts as
the median. Refresh the times from a run's shard logs with
`python scripts/ci/flow_shards.py --from-logs <logs>` when the shards drift
apart by more than a minute or two. A test file that can't share the runner with others
should get its own serial step rather than turning xdist off.

## Where the runner time goes

Measured over 20.7 hours of OpenAdapt Actions history (2026-11-20 05:55 to
2026-11-21 02:38 UTC): 2,000 workflow runs and 10,522 jobs, covering 119
pull-request commits and 35 merges. Counting only jobs that ran to a pass or
a failure, the repository used about 13,600 runner-minutes: 57% on pull
requests and 39% on pushes to main. Running jobs had a median of 12, and at
the 90th percentile they filled the org's 20 runners. A sample on
2026-11-21 from 02:56 to 03:02 UTC found 16 to 21 jobs running and 102 to 121
waiting across the org. A typical pull-request commit ran 29 jobs (90th
percentile 39) and used 79 runner-minutes.

Pull-request jobs by runner-minutes:

| Job | Runs | Median min | p90 min | Runner-min | Failed commits (only failing job) |
|---|---|---|---|---|---|
| `flow core unit` (3 shards) | 218 | 14.8 | 19.4 | 3,280 | 24 (16) |
| `flow core critical` | 78 | 6.7 | 8.2 | 528 | 0 |
| Desktop replay `windows replay` | 85 | 5.5 | 7.6 | 474 | 9 (6) |
| CodeQL `Analyze (python)` | 108 | 2.7 | 8.1 | 405 | 0 |
| `flow on-prem offline` | 82 | 4.2 | 4.5 | 333 | 0 |
| `verify facade` | 88 | 3.7 | 4.1 | 325 | 1 (1) |
| `flow agent frameworks` | 83 | 3.0 | 3.5 | 249 | 0 |
| `launcher / run-ci` | 112 | 2.5 | 2.8 | 201 | 7 (2) |
| `verify clean install` py3.10 | 88 | 1.9 | 2.1 | 168 | 0 |
| `flow core lint` | 87 | 1.9 | 2.3 | 166 | 5 (3) |
| Flow MCP compatibility (2 SDKs) | 214 | 0.5 | 0.6 | 114 | 0 |

On main, every merge ran the full post-merge tier: Flow's two unit shards
(about 27 minutes each), CodeQL on all three languages (563 runner-minutes
in the window), and the launcher on six Python and OS lanes, three of them on
macOS.

`flow core unit` takes 42% of pull-request runner time, and it sets how long
`ci` takes. Its shards take about 15 minutes, against the five this file
planned for. Of the fast lane's 128 worker-minutes, 56 are cases over 5 s
outside the safety exemptions in `packages/flow/tests/nightly_only.txt`,
which was profiled on 2026-10-28. In the failing pull-request runs
measured, only 1 of 23 failed on those cases alone.

## Releases

One pattern for every PyPI package: merging a reviewed version bump is the
authorization to publish it. No one dispatches a release.

- **Desktop** (`desktop-release.yml`) publishes its wheel, sdist and native
  installers as one release.
- **types, flow, agent, capture, privacy, tray, verify, kernel and parity**
  publish through `release-package.yml`.

Both start after each Packages run on main, every three hours, and on a
dispatch. The dispatch is a fallback for the same commit, not an approval.
A package publishes only when all of these hold:

- The newest commit on main's first-parent history that changed the package
  has a successful push run on main, with the package's own jobs run and
  passed (`scripts/ci/newest_green.py`). A push run on a later first-parent
  commit counts too when the package's tree there is identical and its jobs
  ran and passed, as when the merge queue pushes several merges at once
  (proposal A in `scripts/ci/post_merge_batching.md`). Otherwise a cancelled
  or failed run blocks the release until a re-run passes.
- Its version is not on PyPI, is higher than every version there, and has no
  tag yet.
- Its CHANGELOG.md starts with an entry for exactly that version.
- PyPI already serves the lower bound of every package in this list that it
  depends on. Verify waits for openadapt-flow 3.0.0 this way.

Each package's GitHub environment (`pypi-<package>`) still gates its upload.
The release builds main's tip, where the package is unchanged since that
commit, and tags it only after PyPI serves exactly the built files.
`scripts/ci/release_plan.py` makes these decisions, and a run's plan job
prints each package's decision.

A version is never republished. A half-published version is resumed, not
rebuilt:

- **Re-run the failed jobs** of the run that published it. That reuses its
  built files.
- **Dispatch with `resume`** when PyPI serves the version and its tag exists
  but the GitHub release isn't published. It fetches the files PyPI serves,
  checks them against PyPI's digests, and publishes the release at the
  tag's commit.

A version on PyPI with no package tag counts as done. Capture 1.3.0, Privacy
1.1.3 and Tray 0.3.7 predate package tags.

The launcher (`release-and-publish.yml`) and `@openadapt/program-graph`
(`release-program-graph.yml`) still start from a dispatch. Both refuse to
build unless the newest commit that changed them has a green run on main.

## Concurrency

Every workflow that runs on pull requests uses one rule. A newer push to a
pull request cancels the older run. Every other event gets a group keyed by
its run ID, so a queue group, a push to main, a schedule or a dispatch is
never cancelled or replaced:

```yaml
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
```

The release workflows, `desktop-release.yml` among them, keep a fixed group
and never cancel, so releases run one at a time.

Two workflows that no release reads, `codeql.yml` and `flow-mcp-compat.yml`,
key a push to main on the branch instead of the run ID. One run goes at a
time and nothing that has started is cancelled. When several merges land
while one runs, the newest waiting push replaces the older waiting ones,
because its tree contains their code. Never do this for `packages.yml`,
`main.yml` or any workflow `scripts/ci/newest_green.py` or
`desktop-release.yml` reads: releases need a passed push run on the exact
commit that changed the package (see below).

`packages.yml` follows the same rule as the others (its group is named
`packages-…`). It used to let a push to main without a Desktop change cancel
an older one, judging the change from the push payload's file lists. Those
lists missed Desktop files on PR merge pushes, so Desktop-changing runs were
cancelled and Desktop 0.23.0 and 0.24.1 never released. Now no push to main is
cancelled. `desktop-release.yml` also no longer depends on one particular run:
each time Packages completes on main, and every three hours, it releases from
the newest Desktop-changing commit's latest successful Packages push run.

## Caches

Every `setup-uv` step sets `enable-cache: true` and keys the cache on the
`uv.lock` files its job installs from; uv takes seconds where pip took two to
three minutes.
npm uses `cache: npm`. The Tauri builds use `Swatinem/rust-cache`, and the
Rust audit caches its `cargo-audit` binary. The release workflows keep caching
off on purpose: release builds start from a clean cache.

## Merge queue settings

How many queue runs happen per merged pull request is a repository setting,
not a workflow one. With "Maximum pull requests to build" at 3, the queue
builds up to three overlapping groups at once ([A], [A,B], [A,B,C]), and each
runs the queue tier. The queue tier is lean, so overlap costs less than it
used to. Each merge then runs the post-merge tier once per push to main, so
batching several pull requests into one group saves that too. To batch, build one
group at a time and let it collect several pull requests, for example: build
1, merge at least 1 and at most 10, and wait 5 minutes to fill a group. Those
are branch-protection settings, so an admin changes them. How GitHub fills a
group at those values hasn't been tested here; check the result on the next
few queue runs.

## Locked installs

Every job installs Python packages from a uv lockfile, test tools included, so
nothing changes version between two runs of the same commit. A floating
pytest 9.2 once broke flow-unit on every pull request at once.

- Jobs that own a package directory run `uv sync --locked`, then
  `uv run --no-sync` or `uv run --locked`.
- Jobs that install into the setup-python interpreter run
  `scripts/ci/locked_install.py`. It exports each named lock with
  `uv export --locked` and installs it with `--require-hashes --no-deps`.
  In-tree packages then install editable without dependencies, and
  `uv pip check` fails the job if one of them needs something no lock has.
  Where an in-tree sibling needs newer dependencies than the published copy
  another lock names, the job adds the sibling's own lock after it. For
  example, flow-unit installs Flow's lock, then Capture's.
- Jobs that test no package of their own (Python support, platform manifest,
  wheel builds, release builds) use the groups in `.github/ci-tools/uv.lock`.
  The Desktop audit's pip-audit has its own lock in `.github/ci-tools/audit/`,
  because the fixed filelock it pulls in needs Python 3.11.

When a job fails with "The lockfile at `uv.lock` needs to be updated", run
`uv lock` in that directory and commit the lock.
`packages/agent` and `packages/connectors/eligibility` lock against the
in-tree Flow, so a Flow version or dependency change, a release included,
needs `uv lock` in both.
`tests/test_ci_locked_installs.py` fails on any workflow install that resolves
at run time. The few that do on purpose are listed there with their reasons:
the launcher's check of what a user's pip picks, the uv bootstrap and the
Harness² commit pin.

## Dependabot

`.github/dependabot.yml` opens grouped version-update pull requests weekly.
One uv entry covers every lock except Desktop's and opens at most two pull
requests a week, each across all of those directories: `test-tools` (pytest
and its plugins, ruff, mypy, Playwright, build, pip, pip-audit, twine) and
`python` (everything else). Desktop's uv, npm and cargo locks keep their own
entries. Security updates are not grouped.
