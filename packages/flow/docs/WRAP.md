# Wrap an agent task

`openadapt wrap` lets an agent do a task, reads the save back from the
system of record, compiles the run into a program, and admits it. Later
calls with new inputs run the program instead of the agent: no model calls,
and every save is read back again.

## Try it with one command

```bash
export ANTHROPIC_API_KEY=...
uvx --python 3.12 'openadapt[wrap]@latest' wrap --example
```

`--example` runs the whole loop on a bundled sample task. Nothing leaves the
computer except the agent's model requests.

1. A synthetic clinic app (MockMed) starts on `127.0.0.1`. Its patients and
   notes are made up.
2. **Run 1.** OpenAdapt's built-in Claude agent opens a patient's referral,
   starts a Triage encounter and saves a note, in a headless browser. The
   save is read back from the app's records. The run is compiled, a canary
   runs with another note, and the draft is admitted.
3. **Run 2.** A new note runs the compiled program through its MCP tool. It
   makes no model calls, and the save is read back again.

It prints each run's model calls, cost and time, the record the app holds
after run 2, and the folder with every file it wrote:

```text
Run 1: claude-opus-5-5 does the task (note "Synthetic follow-up in two weeks").
  ...
Run 2: the compiled program, new input (note "Recheck knee in ten days").
  0 model calls, $0.0000, ...; status VERIFIED

Read back from the app's records (/api/db):
  {"id": ..., "note": "Recheck knee in ten days", "patient_id": "p1", "type": "Triage"}
```

The exit status is 0 only when run 1 was admitted and run 2 made no model
calls and was read back `VERIFIED`. `--json` prints one JSON result instead.

### What the example does differently from a real task

The example is safe to run unattended only because its app and data are
synthetic. A real task differs in three ways:

| | `--example` | A real task (`--task`) |
|---|---|---|
| Who confirms the proposed read-back checks | Confirmed automatically | A person at the terminal (`--person`) |
| Who admits the draft | A throwaway key made in the example's folder | A person, or a registered admitter key (`--admit-key`) |
| Screenshots sent to the model | Unscrubbed, under the recorded opt-out | Scrubbed by the `privacy` extra, unless you opt out |

The throwaway approver and admitter keys live in the example's own folder
(`~/.openadapt/wrap/example/<time>/keys`, or `--out`). They are never written
to your key directory and admit nothing else. Each unscrubbed send is
recorded in `~/.openadapt/unscrubbed-sends.jsonl`.

### Options

| Option | Default | |
|---|---|---|
| `--max-cost-usd` | `2.0` | Spend cap for run 1. The agent reserves each request's worst case before sending it. |
| `--provider` | the key that is set | `claude` or `openai`. With `openai`, pass `--model` and its reviewed prices (`--price`, `--price-model`, `--pricing-source-url`, `--pricing-verified-at`). |
| `--model` | `claude-opus-5-5` | The model for run 1. |
| `--out` | `~/.openadapt/wrap/example/<time>` | A new, empty folder for the example's files. |

Without a model key the example stops before anything starts and names the
variable to set (`[MISSING_MODEL_KEY]`).

## Wrap your own agent

`openadapt wrap --task task.json --param NAME=VALUE -- COMMAND ...` runs your
agent, any program, for the first run instead of OpenAdapt's built-in agent.
OpenAdapt opens the task's app in its own headless browser and starts
`COMMAND` with three environment variables:

| Variable | What it holds |
|---|---|
| `OPENADAPT_MCP_URL` | A Model Context Protocol endpoint (streamable HTTP) on `127.0.0.1` |
| `OPENADAPT_MCP_TOKEN` | A random token for this run. Send it as `Authorization: Bearer <token>`; other requests get `401` |
| `OPENADAPT_TASK` | The task with its inputs, as the agent should read it |

The endpoint has six tools: `observe` (the page as a listing, with refs such
as `e3` on its controls), `click`, `type_text`, `press_key`, `scroll` and
`finish`. They are the tools OpenAdapt's own agents use, with the same
checks:

- Before a save, the record the task names must be on the screen, or the
  save is refused and the run ends.
- Every save is read back from the system of record. A change to another
  record, a second save or an unreadable store ends the run.
- An action that leaves the task's origins ends the run.
- Every action is recorded for the compiled program.

The command gets no handle to the browser itself, so it can't act around
these checks. It also gets your environment without any `OPENADAPT_*`
variable and without any variable the task's `verify.yaml` reads (each
`${NAME}` reference and each `*_env` value, including every value of a
`secret_env` map, such as a database password or an API token), so
OpenAdapt's own keys and settings and the system of record's credentials
never reach it; its own variables, such as its model key, pass through.

The command runs in its own process group. `--command-timeout` (default 600
seconds) ends the whole group, and so do Ctrl-C and SIGTERM sent to
`openadapt wrap`. Without `--request-id`, the run's request ID is derived from
the task, the command and its inputs, so asking for the same run again
dedupes instead of saving twice. A deduped run prints its earlier result and
says so on stderr; to run it again (for example after a failure), pass a new
`--request-id`. If the earlier attempt was interrupted and may have saved
(`RECONCILIATION_REQUIRED`), check the record in the app first: a new
`--request-id` then could save twice. When no page loaded at the task's
`url` (a typo, or the app is down), the agent never started and nothing can
have been saved: the result is `APP_UNREACHABLE`, and the same command runs
again as a new attempt.

When the command exits, the endpoint closes. Then the run goes through the
same record check, proposed checks, canary and admission as any
`openadapt wrap --task` run (see [JIT_ADMISSION.md](JIT_ADMISSION.md)). Run it
in a terminal with `--person "Your Name"`: you confirm the proposed read-back
checks, review the steps and attend the canary there. Without `--person`, run 1
stays a draft, and `wrap run` reports `[DRAFT_NOT_ADMITTED]`.

```bash
openadapt wrap --task task.json --param note="Synthetic follow-up" \
  --person "Your Name" -- python my_agent.py
```

A nonzero exit makes no program, and `openadapt wrap` exits with the
command's status. The command is stopped after `--command-timeout` seconds
(default 600).

When the privacy extra scrubs what the agent sees, the task's own values (its
record's identity and its inputs) appear as placeholders such as
`⟦task.identity_1⟧` in `OPENADAPT_TASK` and in every listing. Typing a
placeholder types its value. The endpoint's instructions say so too.

[`examples/wrap_command/agent.py`](../examples/wrap_command/agent.py) is a
small agent with no model that does the sample clinic task through the
endpoint, with the `mcp` client SDK:

```python
async with streamablehttp_client(url, headers=headers) as (read, write, _):
    async with ClientSession(read, write) as session:
        await session.initialize()
        listing = await session.call_tool("observe", {})
```

OpenAdapt can't see the model calls your command makes, so `openadapt wrap`
reports run 1's cost as unknown.

### Claude Code and Codex

`claude` and `codex` don't read those three variables, so `openadapt wrap`
connects them for you. Any other command is started unchanged.

| Command | What is added for the run |
|---|---|
| `claude` | `--mcp-config FILE --strict-mcp-config`, `--allowedTools` for the six tools, and `--print` when you gave neither `-p` nor `--print`. `FILE` is in a new private folder, mode 0600, holds this run's URL and bearer header, and is deleted when the command exits. |
| `codex` | `exec` when you named no subcommand, and `--profile NAME`, where `$CODEX_HOME/NAME.config.toml` (mode 0600, deleted when the command exits) names the URL and the variable that holds the token. Your own Codex sign-in and settings stay in use. If you already pass a profile, the same two keys go in `-c` overrides. |

The token is never on a command line, and for Codex never in a file. The
task text goes to the command on its standard input, so its values are not
on a command line either. Flags you already pass (`--mcp-config`,
`--strict-mcp-config`, `--allowedTools`) are left as you wrote them. Checked
against Claude Code's and codex-cli 0.177's own `--help`; neither was run
against a model in OpenAdapt's tests.

The command runs as an ordinary process with your permissions. Only the
browser it drives belongs to OpenAdapt.

### Later runs

```bash
openadapt wrap run --task task.json --param note="Recheck knee in ten days"
```

`wrap run` runs the admitted program only: no command and no model calls,
and the save is read back. A task with no admitted program stops with
`[NO_ADMITTED_PROGRAM]` and runs nothing.

## Run once with no task file

```bash
openadapt wrap --url https://your-app.example/invoices \
  --instruction "Submit invoice {invoice}" --param invoice=INV-1042 \
  --learn -- claude
```

`--url` needs no file and no REST, SQL or FHIR read of your app. The run is
attended, at a terminal:

1. The agent does the task in OpenAdapt's browser. It may type only this
   run's `--param` values and the `--on-screen` text.
2. Before a save, the right-record check looks for the `--on-screen` text
   in the form being saved. With no `--on-screen` text it can only look for
   this run's `--param` values, which says the form holds what was typed and
   nothing about which record it is: the prompt then says "not checked" and
   the result has `"right_record": "inputs_only"`.
3. The save is held. You see the control, the page and the values, and answer
   `Send this save? [y/N]`. Anything but yes refuses it. Without a terminal
   nothing runs.
4. After the save, the page is opened again in a second, read-only tab.
   `--reopen-url` names the record's page (`{name}` is an input) and is also
   read before the agent acts; without it, the page the save landed on is
   reopened. A typed value counts only when it is there now and was not
   shown before the save. Each `--expect FIELD=VALUE` is compared with the
   form field of that name on the reopened page, and counts as a change
   when `--reopen-url` showed another value in that field beforehand.

So a task whose only input is a record number the page already shows (as
above) needs `--expect` and `--reopen-url` to reach `READ_BACK`:

```bash
openadapt wrap --url https://your-app.example/invoices \
  --instruction "Submit invoice {invoice}" --param invoice=INV-1042 \
  --expect status=Submitted \
  --reopen-url "https://your-app.example/invoices/{invoice}" -- claude
```

A sign-in value comes from `OPENADAPT_FLOW_SECRET_<NAME>` for a parameter the
task file names and `--param` does not give. It is never shown at the
prompt, used to identify the record, looked for on the reopened page or
written to a draft. The recording leaves it out when it is typed into a
password field or any field of a form that has one. Every value typed into
such a form is left out, so a save from that form ends `UNCHECKED`.

| Result | Meaning |
|---|---|
| `READ_BACK` | The reopened page shows a change this run declared: a typed value that was not there before the save, or an `--expect` field that now reads as declared and did not before. Nothing typed is missing and every `--expect` field reads as declared. Exit 0. |
| `READ_BACK_MISMATCH` | A save went out and an `--expect` field shows another value. Check the record. |
| `READ_BACK_MISSING` | A save went out and a typed value is not on the reopened page. Check the record. |
| `UNCHECKED` | A save went out and nothing could be counted: the page could not be reopened, it already showed the typed values and no `--expect` field changed, or it has no field with an `--expect` name. Check the record. |
| `SAVE_NOT_APPROVED`, `REFUSED_WRONG_RECORD`, `SCOPE_REFUSED` | No save was sent. |
| `APP_UNREACHABLE` | The browser did not start or no page loaded at `--url`; the agent never started. |

`READ_BACK` is a screen check, as a careful person would do it. It is not a
read of the app's records, so this path never reports `VERIFIED`, admits
nothing and compiles nothing. `--expect FIELD=VALUE`, `--on-screen TEXT` and
`--policy NAME` are the same keys a task file has. `--policy` must name a
shipped policy and is only recorded in the task file: an attended run is
governed by the held save and the task's scope, not by a policy's rules.

### Keep it as a task file: draft, then pin

`--learn` (or `--draft-out PATH`) writes what OpenAdapt's recorder observed
to `.openadapt/tasks/<name>.draft.yaml`: where the run started, the origins
the tab reached, the heading on screen when the save was held, the text that
was typed, and (with `--reopen-url`) the fields of the record that changed
and were not typed. Nothing the agent said is read. The draft always has
`status: draft` and empty `canary_params`.

A draft runs attended only. `openadapt wrap run`, `--serve`, `--person` and
an admission key all refuse it (`[DRAFT_NOT_PINNED]`). A person accepts it:

```bash
openadapt wrap pin .openadapt/tasks/submit-invoice.draft.yaml --person "Your Name"
```

`pin` needs a terminal (piped input is refused). It shows what the task may
do and what changed since the last pinned version, asks once, then writes
`submit-invoice.yaml` with `status: pinned` and `submit-invoice.yaml.sha256`
beside it. Every later load compares the file's bytes with that hash, whatever
`status` says: an edit after pinning (a new origin, a looser `expect`, a
deleted `status`) is refused with `[TASK_CHANGED]` until someone pins again.
Commit both files, so a change to the contract is a code review. The hash
file is in the same folder as the task, so it stops an edit that nobody
reviewed; it is not a signature, and someone who can rewrite both files can
replace both.

`openadapt wrap init ["INSTRUCTION"] [--url URL] [--out task.yaml]` writes a
starter file with every key present and a note above each. It never
replaces a file without `--force`.

## Wrap your own task

A task file is JSON, or YAML when its name ends in `.yaml` or `.yml`, with
the same 64 KiB cap, required keys and refusal of unknown and duplicate
keys. A setup problem prints the file, a fixed code and the next command,
for example `[TASK_FILE_NOT_FOUND]`, `[INVALID_TASK_YAML]`,
`[INVALID_TASK_KEYS]` or `[TASK_CHANGED]`; it never prints a value from the
file or from your inputs.

A task whose `verifier` is `{kind: ui_readback}` is a screen task: it runs
attended, as above. For unattended runs (`openadapt wrap run`), give
`verifier` a `rest`, `sql` or `fhir` read of the app's records and at least
one set of `canary_params`.

Describe the task, its read-back and its record in a task file, then run
`openadapt wrap --task task.json`. See
[WRAP_PUBLISH.md](WRAP_PUBLISH.md#3-describe-the-task) for the file and the
admission options, and [JIT_ADMISSION.md](JIT_ADMISSION.md) for what
admission requires.
