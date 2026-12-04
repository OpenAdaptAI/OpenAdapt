# @openadapt/wrap

Run a TypeScript browser agent once, then replay what it did with no agent.

The first run of a task (Run 1) goes through your agent: a Stagehand or
Browser Use loop, a model that returns actions, or a plain Playwright script.
When the save shows on screen, the steps are compiled into a small JSON
program. Every later run with new values (Run 2, 3, ...) replays that program
and makes no agent calls.

Each run also:

- claims the record in a work lease first, so two workers or a retry never
  save the same record twice;
- stops instead of guessing when a field, a button or the saved screen isn't
  what the program expects;
- returns a receipt signed with Ed25519 that anyone with your public key can
  check offline.

It runs in Node 20 or later and has no runtime dependencies.

## Install

```sh
npm install @openadapt/wrap playwright
```

Playwright is an optional peer: any page with `goto`, `fill`, `click` and
`innerText` works.

## Use

```ts
import { chromium } from 'playwright'
import { autoCompile, generateSigningKey, verifyReceipt, wrapPlaywrightPage } from '@openadapt/wrap'

const { privateKeyPem, publicKeyPem } = generateSigningKey()

// Your agent. It gets a recording driver and calls `submit` for the one save.
async function agent(driver, params) {
    await driver.goto('https://crm.example.com/contacts/new')
    await driver.fill('#name', params.name)
    await driver.fill('#email', params.email)
    await driver.fill('#contact-id', params.contact_id)
    await driver.submit('#save')
}

const compiler = autoCompile(agent, { workflowId: 'new-contact', app: 'crm', signingKey: privateKeyPem })
const browser = await chromium.launch()
const page = await browser.newPage()

// Open the saved record in a new tab and return its text, so the check reads
// the stored record and not only the success page.
async function reopenText(params) {
    const tab = await browser.newPage()
    try {
        await tab.goto(`https://crm.example.com/contacts/${params.contact_id}`)
        return await tab.innerText('body')
    } finally {
        await tab.close()
    }
}

const result = await compiler.run(wrapPlaywrightPage(page, { reopenText }), {
    name: 'Sasha Kerr',
    email: 'sasha@example.com',
    contact_id: 'C-1002',
})
result.outcome // 'VERIFIED', 'DUPLICATE_SKIPPED' or 'STOPPED'
result.agentCalls // 1 on Run 1, 0 after that
verifyReceipt(result.receipt, publicKeyPem) // true
```

`examples/playwright.ts` runs this end to end against a contact form it serves
on 127.0.0.1:

```sh
npm run build:test && node build/examples/playwright.js
```

```text
C-1001: VERIFIED (cold), agent calls 1, saves 1, receipt confirmed (reopened), signature verifies
C-1002: VERIFIED (warm), agent calls 0, saves 1, receipt confirmed (reopened), signature verifies
C-1002: DUPLICATE_SKIPPED (warm), agent calls 0, saves 0, receipt blocked (unchecked), signature verifies
the app saved 2 contacts
```

An agent can also return one action per call instead of driving the page:

```ts
const agent = {
    act(observation, task, history) {
        // observation.screenText, task.params; return the next action
        return { type: 'fill', target: '#name', value: task.params.name }
    },
}
```

Action types are `goto`, `fill`, `click`, `submit` (or `click` with
`commit: true`) and `done`. Each `act` call counts as one agent call.

## What a run does

**Run 1.** No program is cached for `(app, workflowId)` yet. The agent works
through a recording driver. Filling fields is never held. The save is: before
it is sent, `onBeforeCommit(card)` (when given) sees the staged values, and
anything but `true` means nothing is sent. After the save the visible page
text is read back, and the saved record is reopened with the driver's
`reopenText(params)`. When every typed value shows on both as whole words and
no new error text (`error`, `invalid`, `failed`, `could not` and others)
appeared, the run is `VERIFIED` and the program is written to
`.openadapt/auto_compile/programs/` (or `cacheDir`). Each typed value is
replaced by the name of the parameter it came from, so the program holds no
values.

A trace is compiled only when it will replay to the next record. Run 1 is
still `VERIFIED` but not compiled when a typed value isn't exactly one
parameter's value (a formatted or combined value, or one the agent made up:
pass it as a parameter), when a parameter with a value was never typed into
a field, or when a URL or selector holds a parameter value or looks like a
record id (`/contacts/48213/edit`). An empty fill binds no parameter.

**Run 2..N.** The program is replayed with the new parameters, then saved and
checked the same way. The agent is never called. A parameter that has a value
but that no step types (say Run 1 left an optional email blank) stops the run
before anything is done, so the value can't be dropped without a word.

The parameters that name the record (the item key) are `key` when given, else
the ones named like an id (`id`, `*_id`, `*_code`, `*_number`, ...), else all
of them.

Every run ends with one word:

| Outcome | Meaning |
| --- | --- |
| `VERIFIED` | The save was sent once and the post-save check passed. |
| `DUPLICATE_SKIPPED` | The lease says this record was already saved. Nothing was done. |
| `STOPPED` | Anything else. `reason` says what. |

A run stops, and saves nothing, when a step's field is gone, the parameters
don't match the program, the program file was changed, `onBeforeCommit`
refused, the lease can't be reached, or the driver can't reopen the record
(see below). A run whose save was sent but not
confirmed also stops, and leaves the record held as uncertain: no retry or
other worker saves it again until a person checks the record and calls
`lease.resolve(app, itemKey, committed)`. An error from the save click never frees the record by itself: only a
`SaveNotSent` thrown by the driver (it knows nothing was sent) releases it
for a retry.

### The reopened record

`reopenText(params)` opens the saved record again (a detail page, a list
search, best in a new tab) and returns its text. `wrapPlaywrightPage(page, {
reopenText })` passes it through. It may instead return the record's fields
keyed by the selectors the run filled (each value is then compared with its
own field), or `null` when the record isn't there.

The reopened read needs positive evidence that the record exists. `null`, or
text with "not found" wording (`not found`, `no results`, `no such`, ...),
refutes the save. Text that shows only the key values used to look the
record up doesn't pass, since a "no contact C-1001" page shows them too. A success banner that still shows the typed
values does not pass when the reopened record lost one: the run stops, nothing
is compiled, and the record stays held as uncertain. The receipt's
`checked_how` is `reopened`.

`requireReopen` defaults to `true`, as `require_reopen` does in Python: a
driver without `reopenText` stops before the agent is called or anything is
typed, with a `blocked` receipt. A success screen alone can't show a value the
store dropped. When the app has no way to reopen a record, pass
`requireReopen: false`; the check then reads only the post-save screen and the
receipt says `same_screen`:

```ts
const compiler = autoCompile(agent, { workflowId: 'new-contact', requireReopen: false, signingKey: privateKeyPem })
const result = await compiler.run(wrapPlaywrightPage(page), params)
result.receipt.checked_how // 'same_screen'
```

A program compiled from a reopened check keeps asking for `reopenText` in
later runs, whatever `requireReopen` says, and a program compiled with
`requireReopen: false` is checked against the reopened record when the
compiler now requires it.

### Saves outside `submit`

Only `submit` goes through `onBeforeCommit` and the lease, so a plain `click`
on the save control would save with neither. These rules close that:

- List the save controls in `commitTargets` (`['#save']`). A `click` on one of
  them goes through `submit`, and is never recorded as a step, so Run 2 does
  not click it twice.
- Any other click may still save (another selector for the same button), so
  before it is sent the record is marked uncertain in the lease, in Run 1 and
  on replay. A run with such a click that doesn't end in a checked save stops
  with the record held and an `uncertain` receipt. List controls that never
  save (a tab, a menu) in `safeClickTargets` to click them without the hold.
- A `submit` on a control the agent already clicked is refused, with the
  record held the same way.

Once `submit` starts, the recording driver refuses any further `goto`,
`fill`, `click` or `submit`. A second `submit`, or any action while
`onBeforeCommit` is deciding, cancels the save. After the save the run is
not compiled if the agent tried to do more. A program that clicks its save control
as a step is refused when loaded. The agent must use the driver it is given:
a page object it holds on its own is not seen.

### Repairing a moved field

`onDriftRepair(request)` is called in Run 2..N when a `fill` before the save
fails, for example because a field's id changed. The request carries the page
from `driver.html()` (`page.content()` under `wrapPlaywrightPage`) after
`maskHtmlForRepair`: each tag is parsed and written again from its parts;
standard HTML tag and attribute names stay and any other name is masked;
common form words
("Email", "Save", "name") stay, and every other word in text and attribute
values becomes a placeholder like `SYM_1A2B3C4D`. Words from the run's
parameter values and typed values are always replaced. Scripts, styles and
comments are dropped. A page the parser can't read (an unclosed tag, quote
or comment) is never sent: no repair is asked for. The failed selector and the error are masked the same
way, and the parameter is named, never its value. So a repair agent, local or
hosted, gets the page's structure and no field values.

Return a selector (placeholders are turned back into the real words) or
`null`. It is tried once. A selector that is the save control or a field
another step fills is refused. The repaired selector is written to the
program only when the run ends `VERIFIED`; otherwise the program on disk is
unchanged. Clicks are never repaired, since a new click target could be the
save control. `result.repaired` lists what was replaced.

## Receipts

Every result carries a receipt in the format Python's `openadapt.wrap`
writes:

| `receipt.outcome` | When |
| --- | --- |
| `confirmed` | `VERIFIED` |
| `refuted` | The save click went through and the screen shows the values missing or error text |
| `uncertain` | A save was sent and its result is unknown, for example the Save button moved and the click failed |
| `blocked` | Nothing was sent |

The digest covers a canonical JSON payload; the signature is Ed25519 over a
domain string plus that payload. `verifyReceipt(receipt, trustedKeys)` checks
the signature against keys you trust (PEM, `KeyObject` or 64-hex raw key)
and never against the key the receipt carries. It works offline. Receipts
signed here verify in Python with `openadapt.wrap_sdk.verify_wrap_receipt`,
and the other way round. The tests check both directions by running Python
from this checkout with a key made for that test run, and check that both
sides write the same bytes for the same key, fields and time. Without `signingKey`, receipts carry only a SHA-256 digest, which
shows a receipt is intact but not who wrote it.

## Work leases

The lease is `lease` when given; else a `RemoteWorkLease` when
`OPENADAPT_LEASE_URL` is set (with `OPENADAPT_API_KEY` as its bearer key and
`OPENADAPT_LEASE_HMAC_KEY` as its item-key secret); else a `FileWorkLease` in
`<cacheDir>/lease`.

`FileWorkLease` keeps one JSON file per record and takes a per-record lock
with `mkdir`, so any number of processes on one machine can share it. A lock
whose owner process is still alive is never broken, however old it is, and a
holder only ever removes its own lock. A row it can't read (an unknown state,
a bad fence) stops the run rather than counting as free.

`RemoteWorkLease` is for workers on several machines, against
openadapt-cloud's lease API. It sends only what that server accepts:

- `item_key` is `HMAC-SHA256(hmacKey, canonicalItemKey(itemKey))` as 64
  lowercase hex, so no record name or number reaches the server. Pass
  `hmacKey` (16 bytes or more) or set `OPENADAPT_LEASE_HMAC_KEY`; every
  worker needs the same key and the server must not have it. Without one,
  the lease refuses to start and the run stops before anything is done.
- `app` is trimmed and lower-cased and must match `^[a-z0-9][a-z0-9._:-]{0,99}$`.
- `note` is a short code (`submit_in_flight`, `save_verified`,
  `refused_before_commit`, `readback_refuted`, `drift_stopped`, ...); any
  other text is sent as `redacted`.
- `ttl_s` is kept within 1..3600.

Each call is JSON to `<baseUrl>/api/v1/leases/<verb>`:

| Call | Body | Answer |
| --- | --- | --- |
| `POST claim` | `{app, item_key, holder, ttl_s}` | `{decision, granted, fence, expires_at, previous_holder, record}` |
| `POST heartbeat` | `{app, item_key, holder, fence, ttl_s}` | `{ok: true, record}`, or 409 when the claim is lost |
| `POST commit`, `POST uncertain` | `{app, item_key, holder, fence, note}` | same |
| `POST release` | `{..., note, even_if_uncertain}` | same |
| `GET status?app=&item_key=` | | `{record}` |

Times on the wire are ISO-8601 strings; epoch seconds are read too. `decideClaim`, `applyHeld` and
`applyResolve` are the rules as pure functions, for a server to reuse. A
network error on `claim` or `status` throws `LeaseUnavailable` and the run
stops; it is never read as a free record.

## Sign-off before the save

`cloudPrepareGate(baseUrl, { apiKey })` returns an `onBeforeCommit` that sends
the staged save to a sign-off queue and waits for a person:

1. `POST <baseUrl>/api/prepare` with `{type: 'enqueue', card}`, where `card`
   is `zeroPhiPrepareCard(staged)`: each field is bound to its parameter name
   (`$name`), and any label, selector or summary that contains, or shares a
   word with, any value the run holds (parameters, staged fields and values
   the agent typed on its own) is replaced by `(not sent)`. No typed value
   leaves the computer.
2. `GET <baseUrl>/api/prepare?card_id=<id>` every `pollMs` until the status
   is no longer `pending`.

Only `approved` lets the save go, and only when it arrives before
`timeoutMs` runs out. `rejected`, an answer for another card, an HTTP or
network error, or an approval that comes back after the deadline all mean no
save.

## Tests

```sh
npm ci
npm test
```

The suite covers Run 1, compile, and Run 2 with 0 agent calls; five and eight
workers racing for one record (one save); eight processes racing for one
lease file; a renamed field (stops, nothing sent) and a renamed Save button
(stops as uncertain, retry held); `onBeforeCommit` refusing; a click on Save
outside `submit` (held as uncertain); a success banner that shows a value the
reopened record lost (stops, held, not compiled); a driver that can't reopen
(stops before typing) and `requireReopen: false` (`same_screen`); drift repair on a masked
page, with no raw value in what the hook sees and the repair saved only after
a checked save; `RemoteWorkLease`
against a local server that enforces openadapt-cloud's request rules (HMAC
item keys, app and note codes, ISO times, `ttl_s` range); `cloudPrepareGate` approved, rejected, timed out and
unreachable; and receipts, programs and item keys read across Python and
TypeScript. `test/safety.test.ts` covers overlapping saves, clicks that may save,
blank optional fields, missing records, late approvals and lease locks. One
test drives a real headless Chromium against a local form and reopens each
saved contact in a new tab; it is skipped when
no Playwright Chromium is installed
(`npx playwright-core install chromium-headless-shell`), and fails instead
when `CI` is set. The receipt tests run `python3` (with `cryptography`) on
this checkout's `openadapt.wrap_sdk`; they skip without it, and fail when
`CI` is set.

## License

MIT
