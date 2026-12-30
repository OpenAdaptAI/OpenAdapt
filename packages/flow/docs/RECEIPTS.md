# Receipts

A receipt is a signed, itemized record of one run: what it changed, how each
change was checked, and who signed it. It doesn't grade the run.

## What every run writes

`openadapt-flow run` and `replay` with `--run-dir`, and the quickstart, write
two files beside `report.json` when the run ends, whatever its outcome:

| File | What it is | Share it? |
|---|---|---|
| `receipt.json` | The receipt: a DSSE envelope over an in-toto statement, predicate type `https://openadapt.ai/record/run/v1`, signed with this computer's key | Yes, as a public card (below) |
| `receipt.private.json` | The salts and values behind the receipt's commitments (`openadapt.receipt-openings/v1`, mode 0600) | No. It never leaves the computer |
| `receipt.card.json` | The public card (`openadapt.receipt-card/v1`): the same signed envelope with only the Flow version opened (and the program name, for the synthetic tutorial) | Yes |

A stopped run gets a receipt too. The outcome (`VERIFIED`, `STOPPED`,
`UNKNOWN` or `FAILED`) is copied from the run and never upgraded: signing
isn't grading. `OPENADAPT_RECEIPT=off` turns receipts off. Writing one never
changes the run's exit code and calls no model.

## What a receipt says

- the SHA-256 of `report.json` and of the bundle that ran;
- the program's id (a hash, never its name) and version digest;
- the hour the run started;
- the outcome and a reason code;
- one line per write, and one per transaction or write receipt in the run
  folder (`tx-receipt.cose`, `*.receipt.cbor`), named by that file's SHA-256
  so it verifies on its own; each line has where it went (`gui` or `api`), the operation,
  its check (`confirmed`, `refuted` or `not_checked`), the check's strength
  (`read_back`, `same_screen` or `none`), and what it didn't check;
- check counts;
- a disclosure map: salted commitments to the program name, Flow version and
  run id;
- an evidence scope (`evidence_scope`, `openadapt.evidence-scope/v1`): the
  check level the weakest save reached, the receipt word, its basis, the
  wire the run watched, and what the evidence did not cover. `VERIFIED`
  always names the basis that earned it. The baseline is the check a careful
  person does after a save, basis `post_save_screen` (level 1): the form left
  edit mode, no error is shown, and every intended value was read on the
  screen, field by field, and matched. A banner or toast alone never earns
  it. The same check after reopening the record is `reopened_record`
  (level 2). Stronger evidence is a stronger basis on the same word:
  `separate_session` or `fresh_reload` (level 3), and `system_api`,
  `activity_log`, `db_frame` or `owned_connection` (level 4). Anything less,
  such as a field that was not read, is `RECORDED`. The block always lists
  server-side async and outbound effects, and, because a run report has no
  per-read time yet, `read_back_time`. `VERIFIED` means the read-back showed
  the value when it ran, not that it persisted.
- In a browser, the runtime records a post-save screen check for each save
  in `report.json` (`readback.saves[].screen_check`, counts and flags only):
  how many typed values were read under their label and matched, whether
  the form left edit mode, and whether an error appeared. A run checked on
  the acting screen earns `post_save_screen` only when every save's check is
  complete. Without that, and on a backend that can't read the page
  (desktop, Citrix, RDP), its receipt says `RECORDED`, with outcome `UNKNOWN`
  (`below_verified_level`). A regulated profile (`separate_session` or
  stronger) refuses to run a program whose saves can only be checked on the
  screen.
- When the post-save check is complete and reloading the page can't repeat
  the save, the runtime then reopens the record the way a person does: it
  loads the same page fresh in a new tab of the same session and reads every
  typed value again. If they all show, the save is checked at level 2 and
  the receipt names `reopened_record`. If one is missing (the browser showed
  a value the server dropped or refused), the run stops at that save.
  Reloading counts as safe when the save didn't load a new page, or when the
  new page's address has no query string. Otherwise, or on a backend that
  can't reopen, the check stays at level 1 (`post_save_screen`), and a value
  the server dropped while the page still shows it can pass.
- What a reopened check still can't see: an identical older record (same
  values) that first appears after the save, and effects that happen on the
  server later or are sent elsewhere (listed on every receipt).
- Older receipts may say `SHOWN` for a re-read of the acting screen. They
  still verify, and `openadapt receipt verify` labels the word as the older
  format. Receipts written before the evidence scope existed, and a
  `VERIFIED` run whose report has no `readback` block (it made no save), have
  no evidence scope and still verify.

**A receipt and its public card never contain screenshots, typed values,
URLs or page text.** Evidence files, screenshots included, appear only by
SHA-256 digest. A verifier refuses a receipt or card that carries an image,
a base64 blob, a URL or long text (`embedded_content`).

A receipt may also carry **counterparty confirmations**: evidence read from
another party's system about a handoff, such as a referral a portal later
shows as recorded. Each confirmation states the kind of system, how it was
read (a portal read-back, an API, or an acknowledgment message), its state
(`sent`, `acknowledged`, `recorded_as_intended` or `recorded_differently`) and
its own strength. Who the other party is, when it was observed, which fields
it showed and any reason are salted commitments, never shown on a public card.
The verifier prints each one on its own line, for example "Confirmed in the
other party's system at 2026-11-20T23:41:07Z". That line never merges with or
upgrades the signer line: "Signed by this computer" still means only that this
computer signed the statement.

A receipt handed to another party can also be **bound to the bytes it hands
over**: a `payload` subject names the SHA-256 and media type of the MCP tool
result, HTTP body or file. The receiver checks the bytes it got against it.
And it says **how its writes were approved**, from Flow's item approval
binding ([APPROVAL_AND_VERIFICATION.md](APPROVAL_AND_VERIFICATION.md)): the
approval mode (`each_item`, `problems_only` or `not_gated`) and the kind of
approver (a person or an agent delegate) are visible; who approved, the
scope and the time are commitments. A receipt with no approval block says
"No approval recorded", so a receipt never implies authority it doesn't
record.

A receipt can also name **the job it was a run of** (`job_binding`):

```python
from openadapt_flow.receipt_record import write_receipt_record
from openadapt_types import JobBinding, compute_job_digest

write_receipt_record(
    run_dir,
    job_binding=JobBinding(
        job_digest=compute_job_digest(spec),  # an openadapt_types.JobSpecification
        obligation_id="item-0001",  # the work item: the same on every attempt
        attempt_id="item-0001-attempt-2",  # this attempt only
        worker_kind="compiled_replay",
    ),
)
```

The job digest covers what must be true afterwards, what must not change, who
approves, when to stop and the weakest check allowed. It covers no steps,
screen positions or worker, so a program, an agent and a person given the same
job sign the same `job_digest`. The receipt states the job and the worker kind
the caller named; it does not check that the run met the job.

The ids and the job digest are signed in plain text and show on the public
card. Use opaque ids, never a name or record number. Someone who can guess the
whole job specification can confirm it against the digest, and a
`salted_job_digest` on the same receipt doesn't prevent that. A receipt already
written for a run keeps its job: naming another one, or adding one later, is
refused (`already_signed`).

A receipt's signed statement holds at most 65,536 bytes. A run whose statement is
larger gets no receipt (`receipt_too_large`), and nothing is signed or written.

## Who signed it

Each signature names a key id. The verifier's pinned key registry maps that
id to a role; the receipt can't choose its own role.

| Role | Line shown |
|---|---|
| This computer | Signed by this computer |
| The customer's key | Signed by `<org>`'s key |
| OpenAdapt Cloud | Countersigned by OpenAdapt Cloud |
| A public log | Logged publicly |
| A demo key | Demo key: checks only in this demo |
| Anything else | Not verified: unknown signer |

OpenAdapt Cloud countersigns the same envelope; it doesn't issue a separate
object. An unknown key, role or schema fails closed, even beside a valid
signature, and so does a demo key next to a real one.

### Runs on a synthetic app use the demo key

The tutorial, the default quickstart and `replay --demo-app` run on MockMed,
a synthetic app. Their `receipt.json` is signed with this computer's **demo key**, kept under
`<seal home>/demo`. It is never the Seal key, and never a key named by
`OPENADAPT_SEAL_KEY`. A receipt has no field that marks a run as synthetic,
and the receiver's registry decides what a key means. So a synthetic run
signed with this computer's key would read like proof about a real system.

- A receiver that pins this computer's key refuses the receipt
  (`unknown_signer`), and so does `openadapt verify` by default.
- A receiver that pins the demo key with the role `demo` sees "Demo key:
  checks only in this demo".
- Adding this computer's signature to it is refused as a mixed demo
  signature.
- `replay --demo-app` writes no legacy `seal.json`: that format has only the
  Seal key. `--demo-app` with a non-web backend is refused before anything
  runs.
- The run's own `report.json` says so (`"synthetic_app": true`), in an
  encrypted run folder too. The durable manifest says so from the moment the
  run starts, so a resumed run keeps it even if it stopped before its report
  was saved. A folder from an older Flow with a `.synthetic_app` marker file
  counts too. `seal`, `local-seal run` and the on-prem sweep refuse such a
  run (`synthetic_run`) without opening or creating the Seal key.

## Check one

```bash
openadapt verify RUN_DIR              # a run folder, or a folder of them
openadapt verify receipt.json         # one file
openadapt verify https://...          # a published link
openadapt verify FILE --keys keys.json  # also trust an openadapt.receipt-keys/v1 registry
```

`openadapt receipt verify` is the same command. It checks the signatures,
that `report.json` still has the bytes the receipt names, and, with
`receipt.private.json` beside it, every opened value.

Older files still verify, labelled "older format": `seal.json`
(`local-seal/v1`), `public-seal.json` (`public-seal/v1`), Cloud-signed
Execute receipts (`seal-signature/v1`), run summaries (`run-receipt/v2`),
write receipts (`write-receipt/v1`) and transaction receipts
(`tx-receipt/v1` to `v3`, with `--public-key`). `openadapt-flow local-seal anchor RUN_DIR` logs the receipt
in Rekor too (`receipt.anchor.json`, over the payload's SHA-256, so a later
countersignature doesn't change it), and a verifier then adds "Logged publicly
at <time>". For one release Flow also writes `seal.json` beside
`receipt.json`; see
[OFFLINE_SEALS.md](OFFLINE_SEALS.md) for that format, its keys and its
public-log anchor.

## Share one

The public card is the same signed envelope with only allow-listed values
opened. Because the payload is never re-signed, a card can't say anything the
full receipt doesn't. The allow-list is closed and versioned:
`openadapt.public-disclosure/v1` may open the program name, the Flow version
and a GitHub login, and nothing else.

`openadapt receipt publish RUN_DIR` shows every public field and uploads only
after you say yes; `openadapt receipt unpublish RUN_DIR` takes it down. It
uploads an allow-listed card only: never `report.json`, `receipt.private.json`
or a screenshot. Until OpenAdapt Cloud accepts receipt cards, the card it
uploads is the older `public-seal/v1` card.

`openadapt receipt view RUN_DIR` writes the run's offline page. It may show
the run's screenshots, read from the local run folder on the same computer,
labelled "From this computer's run folder: not part of the receipt, never
uploaded".

The format, the commitment formula and shared test vectors are in
[`packages/types/tests/vectors/record-run-v1`](../../types/tests/vectors/record-run-v1/README.md).

## The run summary

```bash
openadapt-flow report-run <run-dir> --receipt share/ --production
```

```bash
openadapt-flow report-run <run-dir> --receipt share/ --production
```

Writes `share/run-summary.png`, `run-summary.json`, and `run-summary.md` locally and
contacts nothing. Only a `VERIFIED` run may use the success rail, so an
unverified run still emits nothing.

### The summary is additive, never redacted

The receipt is **generated from a closed allow-list, never redacted from the run
report**. Subtractive redaction of a run report is unwinnable: burned-in pixels,
OCR text captured precisely because it identifies a record, and free-form halt
reasons all leak, and one missed field is a breach. So the receipt declares its
complete field set and refuses any key outside it:

- outcome, profile, and transaction class (closed enums)
- exact authorization / identity / postcondition / effect coverage
- step, heal, and model-call counts
- the zero over-halt counter
- duration
- the resolution-rung histogram
- evidence classes
- substrate
- a validated package version
- the bundle and receipt digests
- explicit provenance
- an hour-truncated timestamp

There is no screenshot, OCR text, typed value, parameter, URL, hostname,
coordinate, workflow name, operator label, or free text.

### Read every byte before you post it

`run-summary.json` is every byte that would leave the machine, so you can read it
before you post it. A receipt emitted directly by the bundled tutorial is marked
`synthetic-tutorial` and contains no real data by construction. A separate
`report-run --receipt` invocation refuses to guess provenance: pass
`--production` for a saved run. The `tutorial` command emits its bundled
reference receipt directly; a deserialized report cannot prove that provenance.
Route a production receipt through `sanitize` / `review-sanitized` /
`approve-sanitized` before it crosses a trust boundary. See
[`SANITIZED_ARTIFACTS.md`](SANITIZED_ARTIFACTS.md).
