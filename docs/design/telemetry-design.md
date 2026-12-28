# Usage stats

OpenAdapt can send anonymous usage stats: which features are used, how long
they take and whether they work. It sends nothing until a person says yes.

This page lists everything that can be sent. The lists in
[`openadapt/telemetry.py`](../../openadapt/telemetry.py) are the source, and
`tests/test_telemetry.py` fails when this page and the code differ.

An earlier version of this page proposed an error-reporting service that was on
by default. It was never built, and this page replaces it.

## Consent

Usage stats are on only after one of these:

- `[privacy].usage_stats = "share"` in `~/.openadapt/config.toml`. OpenAdapt
  Desktop writes it when a person picks **Share** on first launch or in
  **Settings → Usage stats**. `OPENADAPT_CONFIG_TOML` moves the file.
- `OPENADAPT_TELEMETRY_ENABLED=true`, for managed installs.

One answer covers the CLI, the recorder, Desktop, the tray and the Python SDK
on that computer. Only Desktop asks. The others read the answer and never
prompt, so a computer without one sends nothing.

Each of these turns usage stats off, whatever the file or the variable above
says:

- `DO_NOT_TRACK=1`
- `OPENADAPT_TELEMETRY=0`
- `OPENADAPT_TELEMETRY_ENABLED=false`
- `usage_stats = "off"` in the file (unless a managed install set
  `OPENADAPT_TELEMETRY_ENABLED=true`)

The answer is checked again for every event, so a change takes effect without a
restart. Before consent no install id is made, no recording is read for counts,
and events aren't saved up to send later. Setup steps finished before the
answer are therefore never counted.

## What is never sent

Screenshots, keystrokes, window titles, application names, file paths, email
addresses, task text, workflow and action names, web addresses, option values,
command arguments, setting values, check reasons, receipt contents and error
messages.

This holds because of the types, not a text filter. Every property is a member
of a fixed list, yes or no, or a bounded whole number. No property accepts free
text. A value that doesn't fit is dropped, or becomes `other` where the list
has it. An event name or property that isn't listed is dropped.

- **Commands and options.** A name is sent only if OpenAdapt defines it. A
  mistyped command is `none` or `other`.
- **Errors.** Only the class name goes, and only for classes that Python,
  OpenAdapt or a library it uses defines. A caller's own exception class is
  reported as its nearest listed base class.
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
its hardware. `telemetry_created_at` next to it holds the time it was made.
Deleting both files makes a new install. Because the id is made on the first
event after consent, `is_first_run` and `days_since_install` count from when
sharing began, not from when the software was installed.

Every event sets `$process_person_profile: false` and `$geoip_disable: true`,
which ask PostHog not to build a person profile or look up a location. Like any
web request, the connection itself shows PostHog the sender's IP address.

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
| `app_opened` | none | The engine or tray started, or consent was given |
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

Each event is one HTTPS request to PostHog's capture API, made on a background
thread with a 3-second timeout. A failure is silent and isn't retried. A
command that sent something waits at most 1.5 seconds for it at exit. At most
32 requests are open at once, and further events are dropped.

The project key in the source is public and write-only. The openadapt.ai website
sends the same key to every browser, and it can't read data.
`OPENADAPT_POSTHOG_KEY` and `OPENADAPT_POSTHOG_HOST` send events to another
project, over HTTPS only.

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

One separate thing isn't covered by the Share answer. When a computer runs
workflows for Cloud, Flow's connector adds a short failure summary of fixed
words to the result it returns to Cloud, never to PostHog. It's included unless
`DO_NOT_TRACK=1` or `OPENADAPT_TELEMETRY=0` is set
(`openadapt_flow/failure_signals.py`).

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
