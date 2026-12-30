# Usage stats

OpenAdapt sends anonymous usage stats: which features are used, how long they
take and whether they work. They are on by default. One command turns them off,
and another shows what was sent:

```bash
openadapt telemetry off
openadapt telemetry inspect
```

This page lists everything that can be sent. The lists in
[`openadapt/telemetry.py`](../../openadapt/telemetry.py) are the source, and
`tests/test_telemetry.py` fails when this page and the code differ.

## What turns them on or off

The first rule in this list that decides wins. `openadapt telemetry status`
names it.

| Order | Rule | Result | Source shown |
|---|---|---|---|
| 1 | The computer's policy file has `usage_stats = "off"` under `[privacy]`, or can't be read | Off | `mdm_policy` |
| 2 | `DO_NOT_TRACK=1`, `OPENADAPT_TELEMETRY=0` or `OPENADAPT_TELEMETRY_ENABLED=false` | Off | `env:` and the variable |
| 3 | `OPENADAPT_TELEMETRY=1` or `OPENADAPT_TELEMETRY_ENABLED=true` | On | `env:` and the variable |
| 4 | The nearest `pyproject.toml` has `telemetry = false` under `[tool.openadapt]` | Off | `pyproject.toml` |
| 5 | `~/.openadapt/config.toml` has `usage_stats = "off"` under `[privacy]` | Off | `config.toml` |
| 6 | `~/.config/openadapt/telemetry.json` has `"enabled": false` | Off | `telemetry.json` |
| 7 | Nothing above decides | On | `default` |

The variables also accept `true`, `yes` and `on`, or `false`, `no` and `off`. A
settings file or `pyproject.toml` that exists but can't be read counts as off,
because it may hold a no.

CI machines and managed runners follow the same rules. Events from CI carry
`is_ci` and `is_internal`, so they can be counted apart from people. To turn
usage stats off for one repository's CI, put `telemetry = false` under
`[tool.openadapt]` in its `pyproject.toml`, or set `DO_NOT_TRACK=1`.

The rules are checked again for every event, and once more just before it is
sent, so a change takes effect without a restart. One answer covers the CLI,
the recorder, Desktop, the tray and the Python SDK on that computer.

### The notice

The first `openadapt` command run in a terminal prints a four-line notice
before it sends anything. It is printed once, and
`~/.openadapt/telemetry_notice_shown` records that. A command with `--json` or
`--quiet`, or one whose error output isn't a terminal, leaves the notice for a
later command. Usage stats are still on then, and for code that uses
`openadapt.wrap` or the recorder without the CLI. Set one of the rules above
before the first run if nothing may be sent.

Desktop shows its own notice on first launch, with **Got it**, **Turn off** and
**Inspect what's sent**. Desktop's launch is counted before the notice is
answered.

### The commands

- `openadapt telemetry status` shows whether usage stats are on, the rule that
  decided, the install ID or `none`, the settings file and the address events
  go to.
- `openadapt telemetry off` saves `usage_stats = "off"`, updates
  `telemetry.json` if that file exists, and deletes the install ID and the kept
  requests.
- `openadapt telemetry on` saves `usage_stats = "share"`, and warns when another
  rule still turns usage stats off.
- `openadapt telemetry inspect` prints the latest requests. `--limit` takes 1
  to 20, and `--json` prints one JSON array.

These commands and shell completion report nothing.

### Organizations

To turn usage stats off for every user of a computer, deploy this file:

```toml
[privacy]
usage_stats = "off"
```

| System | Path |
|---|---|
| macOS | `/Library/Application Support/OpenAdapt/policy.toml` |
| Linux | `/etc/openadapt/policy.toml` |
| Windows | `%ProgramData%\OpenAdapt\policy.toml` |

No setting or variable overrides this file. `OPENADAPT_POLICY_TOML` can name a
second policy file, which can turn usage stats off but can't undo a no in the
first. Desktop shows the switch as locked.

### Managed runners

A computer is a managed runner when `OPENADAPT_WORKSTATION_MODE` is
`workstation-runner` or `headless-daemon`, or Desktop was started with
`--mode workstation-runner`. Usage stats are on there by default, and they go
to one of two places:

- **A pinned control plane.** If any setting below holds an address outside
  `openadapt.ai`, events go to `/api/telemetry/ingest` on that address and
  nowhere else. The first such address is used: `OPENADAPT_CONTROL_PLANE_ORIGIN`,
  `OPENADAPT_CLOUD_URL`, `OPENADAPT_HOSTED_HOST`, then `host` under `[hosted]`
  in `~/.openadapt/config.toml`. The tray also checks its own `hosted_url` in
  `tray.json` when none of those settings supplies a custom origin.
- **OpenAdapt.** With no such address, events go to
  `https://app.openadapt.ai/api/telemetry/ingest`.

A pinned address must be HTTPS. If it isn't valid, nothing is sent. A managed
runner ignores `OPENADAPT_TELEMETRY_ENDPOINT` and the PostHog variables. A
queued event is dropped if its destination changes. A runner shows no notice, so its
operator decides with `policy.toml` or a variable.

## What is never sent

Screenshots, keystrokes, window titles, application names, file paths, email
addresses, task text, workflow and action names, web addresses, option values,
command arguments, setting values, check reasons, receipt contents and error
messages.

This holds because of the types, not a text filter. Every property is a member
of a fixed list, yes or no, or a bounded whole number. No property accepts free
text. A value that doesn't fit is dropped, or becomes `other` where the list
has it. An event name or property that isn't listed is dropped.

- **Commands and options.** Only listed names are sent. Benchmark-specific
  options are omitted and unlisted commands appear as `none` or `other`.
- **Errors.** Only built-in exception names and the names in
  `_LIBRARY_ERRORS` are allowed. Other errors use the nearest listed base class.
- **Applications.** The recorder sorts the application's name into one of the
  `app_category` values on this computer and sends the category.
- **Counts.** The recorder counts event types from its own database, opened
  read-only. It doesn't read the keys, coordinates or text for this.

## Facts sent with every event

| Property | Meaning |
|---|---|
| `surface` | Which part sent it (values below) |
| `package`, `app_version` | The Python package and its version |
| `python_version` | Major and minor version |
| `os`, `os_version`, `arch` | Operating system, its version numbers, and processor type |
| `install_method` | `installer`, `uv_tool`, `uvx`, `pipx`, `source`, `conda` or `pip` |
| `is_container`, `is_ci`, `has_gpu` | Yes or no |
| `is_internal` | Yes in CI, or when `OPENADAPT_INTERNAL` or `OPENADAPT_DEV` is set. Desktop also sends it as `internal`, its earlier name |
| `session_id` | A random id for this process |
| `is_first_run` | Whether this process made the install id |
| `days_since_install` | Whole days since the install id was made |

`distinct_id` is a random id made on this computer and kept in
`~/.openadapt/telemetry_id`. It isn't derived from the computer, its user or
its hardware. `telemetry_created_at` next to it holds the time it was made. The
separate `openadapt-telemetry` package shares the ID file, and each keeps an ID
the other made. `openadapt telemetry off` deletes both files, and turning usage
stats on again makes a new ID. `is_first_run` and `days_since_install` count
from the first event, not from when the software was installed.

Every event sets `$process_person_profile: false` and `$geoip_disable: true`,
which ask PostHog not to build a person profile or look up a location. Each
request also carries `timestamp`, the time of the event in UTC.

## Events

### CLI

| Event | Properties | Sent when |
|---|---|---|
| `cli_command_invoked` | `command`, `subcommand`, `flags` | The launcher found the command and is about to run it |
| `cli_command_completed` | `command`, `subcommand`, `flags`, `duration_ms`, `exit_code` | Exit code 0 |
| `cli_command_failed` | `command`, `subcommand`, `flags`, `duration_ms`, `exit_code`, `error_class` | Any other exit code |

### Recordings

| Event | Properties | Sent when |
|---|---|---|
| `recording_started` | `app_category`, `os_backend`, `fps_bucket`, `mode` | The recorder is taking input |
| `recording_paused` | `duration_sec`, `action_count`, `click_count`, `key_event_count`, `scroll_count`, `screenshot_count`, `app_category`, `os_backend`, `privacy_scrub_enabled`, `redaction_count`, `fps_bucket`, `file_size_mb_bucket`, `stop_reason` | Reserved. No recorder can pause yet, so nothing sends it |
| `recording_resumed` | `duration_sec`, `action_count`, `click_count`, `key_event_count`, `scroll_count`, `screenshot_count`, `app_category`, `os_backend`, `privacy_scrub_enabled`, `redaction_count`, `fps_bucket`, `file_size_mb_bucket`, `stop_reason` | Reserved, as above |
| `recording_stopped` | `duration_sec`, `action_count`, `click_count`, `key_event_count`, `scroll_count`, `screenshot_count`, `app_category`, `os_backend`, `privacy_scrub_enabled`, `redaction_count`, `fps_bucket`, `file_size_mb_bucket`, `stop_reason`, `mode`, `outcome` | The recording was saved |
| `recording_failed` | `error_class`, `duration_sec`, `action_count`, `click_count`, `key_event_count`, `scroll_count`, `screenshot_count`, `app_category`, `os_backend`, `privacy_scrub_enabled`, `redaction_count`, `fps_bucket`, `file_size_mb_bucket`, `stop_reason`, `mode`, `error_code` | The recorder didn't start, or stopped without a usable recording |
| `recording_exported` | `error_class`, `duration_sec`, `action_count`, `click_count`, `key_event_count`, `scroll_count`, `screenshot_count`, `app_category`, `os_backend`, `privacy_scrub_enabled`, `redaction_count`, `fps_bucket`, `file_size_mb_bucket`, `stop_reason`, `outcome` | `capture share send` finished, failed or was cancelled |

### Desktop and tray

| Event | Properties | Sent when |
|---|---|---|
| `app_opened` | none | The engine or tray started, or usage stats were turned on while it ran |
| `app_closed` | `active_minutes_bucket` | The engine or tray is closing |
| `session_heartbeat` | `active_minutes_bucket` | Every 15 minutes, only if the app was used since the last one |
| `onboarding_step_viewed` | `step` | A setup step was shown |
| `onboarding_step_completed` | `step` | A setup step was finished |
| `onboarding_completed` | none | The first workflow reached its result |
| `permission_check_result` | `accessibility`, `screen_recording`, `input_monitoring` | A permission answer changed since the last check |
| `view_navigated` | `view` | Another screen was opened |
| `settings_changed` | `setting` | A setting was saved. The key only, never the value |
| `replay_started` | `duration_ms`, `error_class`, `mode`, `outcome`, `error_code` | A replay started |
| `replay_stopped` | `duration_ms`, `error_class`, `mode`, `outcome`, `error_code` | A replay ended |
| `replay_failed` | `duration_ms`, `error_class`, `mode`, `outcome`, `error_code` | A replay couldn't run |
| `teach_started` | `duration_ms`, `error_class`, `mode`, `outcome`, `error_code` | Teaching a fix started |
| `teach_completed` | `duration_ms`, `error_class`, `mode`, `outcome`, `error_code` | Teaching a fix ended |
| `workflow_created` | `mode` | A compile produced a workflow |
| `workflow_compiled` | `duration_ms`, `error_class`, `mode`, `outcome`, `error_code` | A compile ended |
| `workflow_run_started` | `duration_ms`, `error_class`, `mode`, `outcome`, `error_code` | A governed run started |
| `workflow_run_succeeded` | `duration_ms`, `error_class`, `mode`, `outcome`, `error_code` | A governed run finished its work |
| `workflow_run_failed` | `duration_ms`, `error_class`, `mode`, `outcome`, `error_code` | A governed run stopped, was refused or failed |
| `verify_check_completed` | `duration_ms`, `error_class`, `outcome`, `check` | Practice cases, a qualification case or certification ended |
| `cloud_signin_started` | `method` | Sign-in to Cloud started |
| `cloud_signin_completed` | `duration_ms`, `method` | Sign-in worked |
| `cloud_signin_failed` | `duration_ms`, `error_class`, `method` | Sign-in didn't work |
| `update_check` | `update_available` | The daily update check got an answer |
| `update_clicked` | none | The person opened the update link |
| `crash_recovered` | `count` | `openadapt-desktop record` recovered interrupted recordings |
| `cloud_policy_enforced` | `fail_closed`, `narrowed_count`, `policy_source` | An organization's policy limited Discovery, or its limits changed. Never which apps or sites |
| `discovery_lifecycle` | `action`, `level` | Background observation started, paused or resumed, or a person erased its data |
| `auth_handoff_paused` | `outcome`, `provider_kind` | OpenAdapt stopped for a person to sign in. Never the site, client or account |

### Agent wrapper and Seals

| Event | Properties | Sent when |
|---|---|---|
| `wrap_initialized` | `framework`, `wrap_path`, `reopen_checked` | `openadapt.wrap(...)` built a wrapper |
| `wrap_run_completed` | `error_class`, `outcome`, `framework`, `wrap_path`, `step_count`, `reopen_checked`, `latency_ms` | A guarded call or supervised agent run ended |
| `wrap_reopen_check_result` | `outcome`, `framework`, `wrap_path`, `checked_how`, `latency_ms` | A check of the saved result gave an answer |
| `seal_verified` | `error_class`, `outcome`, `latency_ms`, `receipt_kind` | `openadapt verify` or `openadapt seal verify` checked a receipt |

Some events are narrower than their names:

- Only `recording_exported` carries `privacy_scrub_enabled` and
  `redaction_count`, because scrubbing happens when a recording is shared.
- A recording started from Desktop or the tray can be reported by more than one
  package. Count recordings within one `package`.
- `reopen_checked` is true only when the saved record was read again away from
  the screen that saved it.
- `openadapt.wrap` sends at most 200 events of each name per process, so a loop
  can't flood the service. Totals from long-running processes are low.
- The separate `capture` command sends recording events but no `cli_` events.

## Properties

| Property | Allowed values |
|---|---|
| `surface` | `capture`, `cli`, `consent`, `controller`, `desktop`, `dispatch`, `engine`, `seal`, `tray`, `window`, `wrap_sdk` |
| `command` | a command name from OpenAdapt's own list, `none` or `other` |
| `subcommand` | a command name from OpenAdapt's own list, `none` or `other` |
| `flags` | up to 24 option names from OpenAdapt's own list, never their values |
| `duration_ms` | whole number from 0 to 1,000,000,000 |
| `exit_code` | whole number from 0 to 1,000,000,000 |
| `error_class` | class name of a known exception, or its nearest known base class |
| `duration_sec` | whole number from 0 to 1,000,000,000 |
| `action_count` | whole number from 0 to 1,000,000,000 |
| `click_count` | whole number from 0 to 1,000,000,000 |
| `key_event_count` | whole number from 0 to 1,000,000,000 |
| `scroll_count` | whole number from 0 to 1,000,000,000 |
| `screenshot_count` | whole number from 0 to 1,000,000,000 |
| `app_category` | `browser`, `communication`, `database`, `design`, `document`, `erp_crm`, `file_manager`, `ide`, `other`, `spreadsheet`, `terminal` |
| `os_backend` | `linux_wayland`, `linux_x11`, `macos`, `other`, `windows` |
| `privacy_scrub_enabled` | yes or no |
| `redaction_count` | whole number from 0 to 1,000,000,000 |
| `fps_bucket` | `0-1`, `1-5`, `5-10`, `10-15`, `15-30`, `30+` |
| `file_size_mb_bucket` | `0-1`, `1-10`, `10-50`, `50-100`, `100-500`, `500-1000`, `1000+` |
| `stop_reason` | `error`, `other`, `startup_incomplete`, `stop_sequence`, `user` |
| `mode` | `automatic`, `branch`, `fix`, `flow`, `governed`, `manual`, `native`, `replay` |
| `outcome` | `COMPLETED_UNVERIFIED`, `FAILED`, `HALTED`, `PASSED`, `ROLLED_BACK`, `VERIFIED`, `blocked`, `cancelled`, `completed`, `confirmed`, `failed`, `halt`, `not_passed`, `not_promoted`, `not_verified`, `passed`, `promoted`, `refused`, `refuted`, `success`, `uncertain`, `unchecked`, `unknown`, `verified` |
| `error_code` | `finalize_failed`, `recorder_failed`, `start_failed`, `stop_failed` |
| `update_available` | yes or no |
| `active_minutes_bucket` | `0-1`, `1-5`, `5-15`, `15-30`, `30-60`, `60-240`, `240+` |
| `step` | `complete`, `executing`, `qualification`, `qualification_after_result`, `reconciliation`, `record`, `recording_setup`, `result`, `review`, `welcome` |
| `accessibility` | yes or no |
| `screen_recording` | yes or no |
| `input_monitoring` | yes or no |
| `view` | `advanced`, `check`, `cloud_dashboard`, `desktop_app`, `library`, `login`, `needs`, `needs_attention`, `other`, `portal`, `qualify`, `record`, `results`, `run`, `runner`, `sample`, `settings`, `setup`, `stops`, `tasks`, `teach`, `watch`, `welcome` |
| `setting` | `cloud_sync`, `deployment_lane`, `hosted_host`, `other`, `phone_portal`, `poll_interval_s`, `runner`, `shadow_mode`, `update_check` |
| `method` | `browser`, `pairing`, `paste` |
| `check` | `certification`, `practice`, `qualification_case` |
| `count` | whole number from 0 to 1,000,000,000 |
| `framework` | `anthropic`, `autogen`, `browser_use`, `crewai`, `google_adk`, `langchain`, `langgraph`, `llama_index`, `openadapt`, `openai`, `openai_agents`, `other`, `playwright`, `pydantic_ai`, `python_callable`, `smolagents` |
| `wrap_path` | `auto_compile`, `callable`, `proxy`, `transducer` |
| `step_count` | whole number from 0 to 1,000,000,000 |
| `reopen_checked` | yes or no |
| `checked_how` | `caller_check`, `other`, `reopened`, `same_screen`, `separate_session`, `system_of_record`, `unchecked` |
| `latency_ms` | whole number from 0 to 1,000,000,000 |
| `receipt_kind` | `file`, `folder`, `link`, `other` |

## Sending

Each event is one HTTPS request, made on a background thread with a 3-second
timeout. A failure is silent and isn't retried, and a redirect isn't followed. A
command that sent something waits at most 1.5 seconds for it at exit. At most
32 requests are open at once, and further events are dropped.

### Where events go

Except on a managed runner, the first row that applies decides:

| Set | Address |
|---|---|
| `OPENADAPT_TELEMETRY_ENDPOINT` | That address |
| `OPENADAPT_POSTHOG_HOST`, `OPENADAPT_POSTHOG_KEY` or `OPENADAPT_POSTHOG_PROJECT_API_KEY` | `/capture/` on that PostHog host, or on `https://us.i.posthog.com` if only a key is set |
| None of these | `https://app.openadapt.ai/api/telemetry/ingest` |

Only HTTPS addresses are accepted. With any other, nothing is sent.
`openadapt telemetry status` prints the address in use.

The body is a JSON object with `event`, `distinct_id`, `properties` and
`timestamp`. A request to PostHog also has `api_key`. The project key in the
source is public and write-only. The openadapt.ai website sends the same key to
every browser, and it can't read data.

### IP addresses

No event contains an IP address, but any web request shows the sender's address
to the server that receives it. The service at `app.openadapt.ai` must drop the
address before it stores or forwards an event: it must not log it with the
event, and must not pass it on in a header or property. That code is in the
Cloud service, not in this repository. Events sent straight to PostHog show
PostHog the sender's address.

The last 20 requests stay on this computer in
`~/.openadapt/telemetry_recent.jsonl`, readable by its owner only, with the
project key replaced by `[redacted]`. `openadapt telemetry inspect` and Desktop
read that file. A request is listed even if the network then failed.
`openadapt telemetry off` and the switch in Desktop delete the file, because
each request holds the install ID. To keep a copy, run
`openadapt telemetry inspect --limit 20 --json` first.

The core uses only Python's standard library. Capture, Desktop and the tray are
installed without the launcher, so each carries a byte-identical copy named
`_telemetry_core.py`. To change it, edit `openadapt/telemetry.py` and copy it
over the three. A test fails when a copy differs.

## Where nothing is sent

- `scripts/commons_ci_gate.py` and the rest of the Commons checks. They run in
  contributors' CI and never load this code.
- The receipt viewer in `packages/seal-view`. It makes no network requests.
  `seal_verified` comes from the Python command that checks a receipt.
- The browser extensions, and the runtime in `packages/flow`.

When a computer runs workflows for Cloud, Flow's connector adds a short failure
summary of fixed words to the result it returns to Cloud, never to PostHog.
The rules above turn it off too (`openadapt_flow/telemetry_policy.py`).

## Update check

Desktop releases are `openadapt-desktop-vX.Y.Z` in the OpenAdapt monorepo.
GitHub's `/releases/latest` names the launcher's `vX.Y.Z` release there, so
`openadapt_desktop/updates.py` reads
`GET https://api.github.com/repos/OpenAdaptAI/OpenAdapt/releases?per_page=50`
and takes the newest release that isn't a draft or prerelease and whose tag
starts with `openadapt-desktop-v`. When that's newer than the installed
version, the window shows "OpenAdapt X.Y.Z is available" with a link to the
release page. Installing stays manual until the signed Tauri updater feed
exists (see RELEASES.md and `src-tauri/src/main.rs`).

- At most once a day (`~/.openadapt/update_check.json` records the last
  attempt), in the background, with a 5-second timeout. Failures are silent.
- The request sends only `Accept` and a fixed `User-Agent`: no install id,
  version, token, or account. GitHub sees what any HTTP client shows it.
- On by default. `[privacy].update_check = false`, the Settings switch, or
  `OPENADAPT_UPDATE_CHECK=false` turns it off. `DO_NOT_TRACK` doesn't, since
  the check sends nothing about the person.
- GitHub doesn't report per-request counts, so a completed check also sends an
  `update_check` usage event (`update_available` plus the base properties),
  but only when usage stats are on.
