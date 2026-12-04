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

const compiler = autoCompile(agent, {
    workflowId: 'new-contact',
    app: 'crm',
    signingKey: privateKeyPem,
    // The page every record starts from. A goto anywhere else is not compiled.
    reusableUrls: ['https://crm.example.com/contacts/new'],
    // The controls on it that are the same for every record. A fill or Save
    // on any other selector (one row of a list, say) is not compiled.
    reusableTargets: ['#name', '#email', '#contact-id', '#save'],
})
const browser = await chromium.launch()
const page = await browser.newPage()

// Open the saved record in a new tab and return its fields keyed by the
// parameter each value came from, so each stored value is compared with what
// was typed. Null when the record isn't there.
async function reopenText(params) {
    const tab = await browser.newPage()
    try {
        const resp = await tab.goto(`https://crm.example.com/contacts/${params.contact_id}`)
        if (!resp || resp.status() === 404) return null
        return {
            name: await tab.innerText('.contact-name'),
            email: await tab.innerText('.contact-email'),
            contact_id: await tab.innerText('.contact-id'),
        }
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
`reopenText(params)`. When every typed value shows on the page as whole
words, no new error text (`error`, `invalid`, `failed`, `could not` and
others) appeared, and every field of the reopened record equals what was
typed into it, the run is `VERIFIED` and the program is written to
`.openadapt/auto_compile/programs/` (or `cacheDir`). Each typed value is
replaced by the name of the parameter it came from, so the program holds no
values.

A trace is compiled only when it will replay to the next record. Run 1 is
still `VERIFIED` but not compiled when a typed value isn't exactly one
parameter's value (a formatted or combined value, or one the agent made up:
pass it as a parameter), when a parameter with a value was never typed into
a field, when a `goto` opens a URL that is not in `reusableUrls` (an edit
page such as `/contacts/abcdef/edit` names one record however its slug
looks), when a filled field, a clicked control or the Save control is not in
`reusableTargets` (on a page that lists every record, `#row-alpha .email` or
`#row-alpha .edit` names one row though nothing in it matches a parameter),
when one field is filled twice,
or when a URL or selector holds a parameter value. An empty fill binds no
parameter.

**Run 2..N.** The program is replayed with the new parameters, then saved and
checked the same way. The agent is never called. A parameter that has a value
but that no step types (say Run 1 left an optional email blank) stops the run
before anything is done, so the value can't be dropped without a word. The
cached program is held to the compile rules again before anything is done:
a `goto` outside `reusableUrls`, a field, click or Save control outside
`reusableTargets`, a field filled twice or a click outside `safeClickTargets`
stops the run, so a program cached before an option changed, or written
elsewhere, can't open or write Run 1's record or click an undeclared control.

When the program can't be written to the cache (a read-only directory, a
full disk) after a save was checked, the run still returns `VERIFIED` with a
`confirmed` receipt and the code `verified_cache_failed`
(`verified_repair_cache_failed` for a repaired replay, whose old program
stays cached).

Parameters must be strings, finite numbers or booleans: `run` throws a
`TypeError` for NaN, Infinity or an object before anything is claimed or
typed, since the receipt couldn't hold it.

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
for a retry. `settleOnce` sends a save only after `lease.reserve(claim)`
succeeds: one lease operation that marks the row uncertain only when the
claim still holds it and it is not uncertain yet. On a claim an earlier or
concurrent save already reserved it sends nothing and returns
`NEEDS_RECONCILE`; on a lost claim it returns `WAIT`. Two calls with one
claim, in one process or in several, never both send.

### The reopened record

`reopenText(params)` opens the saved record again (a detail page or an API
read, best in a new tab) and returns its fields, or `null` when the record
isn't there. Key each field by the parameter its value came from (`name`,
`email`) or by the selector the program fills (`#name`); a parameter key is
looked up first. Selector keys work only while no field is repaired: a
repaired field is looked up by its parameter alone, then and on every later
replay (see below). `wrapPlaywrightPage(page, { reopenText })` passes it
through.

Every filled field must be in the record and equal what was typed into it,
an emptied field included: a replay that clears the email is refuted when the
record still holds the old one. One stored field confirms one filled field
only, so a Run 1 that types one parameter into two fields is refused before
Save, and a cached program that does is refused when loaded. A typed value
is bound to the one parameter that holds it; an empty one is bound to none
and is looked up by selector, unless `fieldParams` binds it
(`fieldParams: { '#email': 'email' }`), so a record keyed by parameter can
confirm a cleared field. A listed field that holds another value than its
parameter's refuses the save. `null`, a missing field or a different value
refutes the save; the run stops, nothing is compiled, and the record stays
held as uncertain. Page text is not accepted: it can't tie a value to its
field or to the record (a "No contact C-1042" page shows the id, and the
word "contact" for a record named Contact), so a text answer never confirms
a save and the record stays held. The receipt's `checked_how` is `reopened`.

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
compiler now requires it. With `requireReopen: false` no field is repaired,
and a cached program with a repaired field stops before typing:
the post-save screen shows a value wherever it landed, so a failed fill or
repaired field stops the run before the save.

### Saves outside `submit`

Only `submit` goes through `onBeforeCommit` and the lease, so the recording
driver sends no other click that could save:

- List the save controls in `commitTargets` (`['#save']`). A `click` on one of
  them goes through `submit`, and is never recorded as a step, so Run 2 does
  not click it twice.
- List controls that never save (a tab, a menu) in `safeClickTargets`. Only
  these clicks are sent outside `submit`, in Run 1 and on replay. A click
  that never saves can still choose a record (a row's Edit button), so a
  trace is compiled and replayed only when each clicked control is also in
  `reusableTargets`.
- Any other click is refused before it reaches the page, since it may be
  another selector for Save. A selector can't be in both lists.
- A `submit` on a control the agent already clicked as safe is refused.
- A `submit` after one field was filled twice with different values is
  refused: the first value would be lost and never checked.

Once `submit` starts, the recording driver refuses any further `goto`,
`fill`, `click` or `submit`. A second `submit`, or any action while
`onBeforeCommit` is deciding, cancels the save. The result waits for every
call the agent started, awaited or not, and any call after that is refused.
After the save the run is not compiled if the agent tried to do more. A
program that clicks its save control as a step is refused when loaded. The
agent must use the driver it is given: a page object it holds on its own is
not seen.

### Repairing a moved field

`onDriftRepair(request)` is called in Run 2..N when a `fill` before the save
fails, for example because a field's id changed. The request carries the page
from `driver.html()` (`page.content()` under `wrapPlaywrightPage`) after
`maskHtmlForRepair`: each tag is parsed and written again from its parts;
standard HTML tag, attribute and ARIA attribute names stay and any other
name is masked. In `id`, `name`, `class` and `for`, on any element, a word
stays readable only when it is a word of a selector in your code
(`reusableTargets`, `commitTargets`, `safeClickTargets`: `email` and
`address` for `#email-address`); every other word becomes a placeholder like
`SYM_1A2B3C4D`. A page can build an id or class from a record's data
(`class="visit-outpatient"`, on another record's row or on a control rendered
for it), so a common form word gets no pass there. Common form words stay
readable only in `type` and `role`, whose values HTML and ARIA enumerate. Text a page shows can be another record's data even where it
names a control (a row header that holds a visit type), so the text of a
label, button, legend, heading or table header, and `aria-label` and
`placeholder`, stays readable only when it is exactly one of `repairLabels`
(label texts from your code, such as `['Email', 'Save']`) and holds no word
of the run's values; otherwise it is one placeholder. Every other attribute value (`value`,
`title`, `data-*`, ...) and every text run elsewhere (a list item, a table
cell, another record's row) is replaced whole by one placeholder, symbols
and form words included. The run's parameter values and typed values are
replaced wherever they appear, symbols and all. Scripts, styles and
comments are dropped. A page the parser can't read (an unclosed tag, quote
or comment) is never sent: no repair is asked for. The failed selector is masked the same
way. The error is a fixed code (`selector_not_found` or `step_failed`), never
the driver's message. The parameter goes as a generated slot (`param_<n>`, n
counting the sorted parameter names), or by name when `repairParamNames`
lists it (names from your code, such as `['email']`); never its value. So a repair agent, local or
hosted, gets the page's structure and no field values.

Return a selector (placeholders are turned back into the real words) or
`null`. It is tried once. A selector that is the save control, a field
another step fills, one an earlier repair in the run already chose, or one
not in `reusableTargets` is refused, and the run stops before the save. Two
steps that would write one selector stop the run before the save too, and so
does a second failed fill once one field was repaired: two repaired fields
could trade places. The repaired field is checked in the reopened record
under its parameter only, never under a selector: a read that follows the
page's selectors agrees with any guess. The cached program uses schema `openadapt.wrap_ts.program/v2` and marks
repaired steps `"repaired": true`, so every later replay checks repaired fields
under their parameter too (version 1 files written before repairs were marked
are refused). Receipts and ASCII string item keys are cross-language compatible
with Python's `openadapt.wrap_sdk` (numeric parts, non-ASCII characters, and `|`
inside multi-part components are refused so Python, TypeScript, and older
workers always compute identical lease digests from the same JSON), while
program files use this SDK's v2 schema. So a repair
that sent a value to the wrong field is refuted, and a repair is confirmed only
when `reopenText` keys fields by parameter. A field filled with no parameter (a cleared one)
is never repaired. The repaired selector is written to the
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
| `uncertain` | A save was sent and its result is unknown, for example the Save button moved and the click failed, or the lease failed after the click |
| `blocked` | Nothing was sent, including a click that threw `SaveNotSent` |

`receipt.dispatched` is true when the save click was made and may have sent
the save, whatever happened to the lease afterwards; `identity.submits`
counts click attempts.

The digest covers a canonical JSON payload; the signature is Ed25519 over a
domain string plus that payload. `verifyReceipt(receipt, trustedKeys)` checks
the signature against keys you trust (PEM, `KeyObject` or 64-hex raw key)
and never against the key the receipt carries. It works offline. Receipts
signed here verify in Python with `openadapt.wrap_sdk.verify_wrap_receipt`,
and the other way round. The tests check both directions by running Python
from this checkout with a key made for that test run, and check that both
sides write the same bytes for the same key, fields and time. Without `signingKey`, receipts carry only a SHA-256 digest, which
shows a receipt is intact but not who wrote it.

The receipt's `reason` is a short code (`verified_compiled`,
`verified_not_compiled`, `step_not_replayable`, `save_completed_unverified`,
...), the same as `result.reasonCode`. `result.reason` says more, and may
name a selector, a URL or the record, so it stays on this computer. The
item key is in the receipt only as a SHA-256 digest.

## Work leases

The lease is `lease` when given; else a `RemoteWorkLease` when
`OPENADAPT_LEASE_URL` is set (with `OPENADAPT_API_KEY` as its bearer key and
`OPENADAPT_LEASE_HMAC_KEY` as its item-key secret); else a `FileWorkLease` in
`<cacheDir>/lease`.

`FileWorkLease` keeps one JSON file per record and takes a per-record lock
with `mkdir`, so any number of processes on one machine can share it. No lock
is ever broken automatically: moving another process's lock aside can't be
done in one step, so a recovery could let two calls in. A lock left by a
process that no longer runs makes calls on that record throw
`LeaseUnavailable`, naming the directory to remove once a person has checked
no worker uses it. A holder only ever removes its own lock. A row it can't read (an unknown state,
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
- `holder` (the `workerId`) must match `^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`;
  any other is refused with `LeaseConfigError` before a request is sent.

Each call is JSON to `<baseUrl>/api/v1/leases/<verb>`:

| Call | Body | Answer |
| --- | --- | --- |
| `POST claim` | `{app, item_key, holder, ttl_s}` | `{decision, granted, fence, expires_at, previous_holder, record}` |
| `POST heartbeat` | `{app, item_key, holder, fence, ttl_s}` | `{ok: true, record}`, or 409 when the claim is lost |
| `POST commit`, `POST uncertain` | `{app, item_key, holder, fence, note}` | same |
| `POST reserve` | `{app, item_key, holder, fence, note}` | same; 409 with `reason: already_uncertain` or `expired` when refused |
| `POST release` | `{..., note, even_if_uncertain}` | same |
| `GET status?app=&item_key=` | | `{app, item_key, record}` |

`POST reserve` marks a held claim uncertain at most once, in one
transaction: it is how `settleOnce` reserves the one save. openadapt-cloud
serves it from [openadapt-cloud#631](https://github.com/OpenAdaptAI/openadapt-cloud/pull/631);
a server without the route answers 404 with no lease answer, and `reserve`
throws `LeaseUnavailable` saying the server has no reserve route, so the run
sends no save and its reason says why.

Times on the wire are ISO-8601 strings; epoch seconds are read too. `decideClaim`, `applyHeld` and
`applyResolve` are the rules as pure functions, for a server to reuse. A
network error on `claim` or `status` throws `LeaseUnavailable` and the run
stops; it is never read as a free record. On `commit`, a lost or unreadable
answer (a dropped connection, a 5xx) throws too and `settleOnce` checks the
fenced row via `status`, so a commit that landed before its answer was lost
still ends `COMMITTED`. On `reserve`, a lost or unreadable answer returns
`WAIT` immediately with zero sends; if the reservation landed on the server
before the reply dropped, the row remains uncertain until reconciled.

## Sign-off before the save

`cloudPrepareGate(baseUrl, { apiKey })` returns an `onBeforeCommit` that sends
the staged save to a sign-off queue and waits for a person:

1. `POST <baseUrl>/api/prepare` with `{type: 'enqueue', card}`, where `card`
   is `zeroPhiPrepareCard(staged)`. Nothing on it is copied from the page,
   the trace or the run's parameters: each field goes as a generated slot
   (`field_1`, ...) or the label you give for its selector in `labels`, and
   is bound to a generated parameter slot (`$param_<n>`), or to `$name` when
   `paramNames` lists the name. A runtime parameter name can itself be a
   record code, so only names from your code go as they are. The origin is
   `portalOrigin` (scheme and host) when you give it, else `app`; the first
   page's URL can name a record. A label, name or origin that holds or
   shares a word with a value the run typed goes as its slot anyway. The
   summary is the workflow id and the field count. No typed value or
   selector leaves the computer.
2. `GET <baseUrl>/api/prepare?card_id=<id>` every `pollMs` until the status
   is no longer `pending`.

Only `approved` lets the save go, and only when it arrives before
`timeoutMs` runs out, counted from before the enqueue request (a slow
enqueue uses up the same budget) AND the server's `signed_audit_payload.merged_bindings`
matches the exact `staged_bindings` sent on enqueue with no added
`parameter_values` overrides. `rejected`, a binding override, an answer for
another card, an HTTP or network error, or an approval that comes back after
the deadline all mean no save.

## Tests

```sh
npm ci
npm test
```

The suite covers Run 1, compile, and Run 2 with 0 agent calls; five and eight
workers racing for one record (one save); eight processes racing for one
lease file; a renamed field (stops, nothing sent) and a renamed Save button
(stops as uncertain, retry held); `onBeforeCommit` refusing; a click on Save
outside `submit` (refused before it is sent); a success banner that shows a value the
reopened record lost (stops, held, not compiled); a driver that can't reopen
(stops before typing) and `requireReopen: false` (`same_screen`); drift repair on a masked
page, with no raw value in what the hook sees and the repair saved only after
a checked save; `RemoteWorkLease`
against a local server that enforces openadapt-cloud's request rules (HMAC
item keys, app and note codes, ISO times, `ttl_s` range); `cloudPrepareGate` approved, rejected, timed out and
unreachable; and receipts and item keys verified across Python and
TypeScript (plus v2 program digest and v1 refusal checks). `test/safety.test.ts` covers overlapping saves, clicks that may save,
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
