import { randomUUID, type KeyObject } from 'node:crypto'
import { mkdir, open, readFile, rename } from 'node:fs/promises'
import { join } from 'node:path'

import { canonicalItemKey, canonicalJson, normalizeText, sha256Hex } from './canonical.js'
import { maskHtmlForRepair, type DriftRepairRequest } from './driftRepair.js'
import {
    FileWorkLease,
    LeaseConfigError,
    LeaseUnavailable,
    RemoteWorkLease,
    isGranted,
    keepAlive,
    waitForItem,
    type LeaseClaim,
    type WorkLease,
} from './lease.js'
import { buildReceipt, loadSigningKey, type CheckedHow, type Receipt, type ReceiptOutcome, type SigningKey } from './receipt.js'
import { settleOnce, type ReadBack, type SettleOptions, type SettleResult } from './settle.js'

/**
 * Run a browser agent once, then replay what it did with no agent.
 *
 * `autoCompile(agent, { workflowId })` returns an `AutoCompiler`. Its
 * `run(driver, params)` does one of two things:
 *
 * - Run 1 (no program cached yet). The agent does the task through a
 *   recording driver. Filling fields is never held. The one save
 *   (`driver.submit(target)`, or a step action of type `submit`) is held:
 *   `onBeforeCommit(card)` sees the staged values and may refuse, and then
 *   nothing is sent. After the save the screen is read back. When every typed
 *   value shows on it and no new error text appeared, the run is `VERIFIED`
 *   and the steps are compiled into a program: each typed value replaced by
 *   the parameter it came from, the post-save check to repeat, and the
 *   parameters that name the record. The program is a JSON file under
 *   `cacheDir` that carries its own SHA-256.
 * - Run 2..N. The program is replayed with the new parameters. The agent is
 *   never called (`agentCalls === 0`).
 *
 * Both runs claim `(app, item key)` in a work lease before touching the form,
 * so two workers or a retry cannot save the same record twice. A save that
 * was sent but not confirmed leaves the lease held as uncertain, so a retry
 * stops until a person checks the record.
 *
 * Only `submit` is gated, so the recording driver sends no other click that
 * could save. A `click` on one of `commitTargets` goes through `submit`; a
 * click on one of `safeClickTargets` (a tab, a menu) is sent as it is; any
 * other click is refused before it reaches the page, since it might be an
 * alternate selector for Save. Once `submit` starts, the recording driver
 * refuses every further `goto`, `fill`, `click` and `submit`, and a second
 * action while the save is being decided cancels it. The run's result waits
 * for every call the agent started, awaited or not. The agent must use the
 * driver it is given; a page it holds on its own is not seen.
 *
 * Only a trace that replays to the next record is compiled: every typed
 * value must come from exactly one parameter, every parameter with a value
 * must be typed somewhere, every `goto` must open one of `reusableUrls` (a
 * page that is the same for every record, such as the new-record form),
 * every filled field, every clicked control and the Save control must be one
 * of `reusableTargets` (a control that is the same for every record, not one
 * row of a list),
 * no field may be filled twice, and no URL or selector may hold a parameter
 * value. On replay, the same rules are checked again against the cached
 * program before anything is done: a parameter with a value that no step
 * types, a `goto` outside `reusableUrls`, a field, click or Save control
 * outside `reusableTargets` or a click outside `safeClickTargets` stops the
 * run.
 *
 * `VERIFIED` needs the reopened record as fields keyed by the parameter each
 * value came from or by the selector the program fills: each value, an
 * emptied field included, must equal its own field, and one stored field
 * confirms one filled field only, so one parameter typed into two fields is
 * refused before Save. A field whose selector a repair chose is looked up by
 * its parameter only, never by a selector, on every later replay too; with
 * `requireReopen: false` no field is repaired, and a cached program with a
 * repaired field stops before anything is done. A saved repair also sets
 * `check_reopened`, so every later replay reads the reopened record. An emptied field is bound to
 * a parameter only through `fieldParams`. Page text can't tie a value to its
 * field or to the record (a "No contact C-1042" page shows the id and the
 * word "contact"), so a text answer from `reopenText` never confirms a save.
 *
 * The program file is this SDK's own format. Version 2 marks repaired steps;
 * a version 1 file (written before repairs were marked) can hold a repaired
 * selector with nothing to say so, and is refused. Python's
 * `openadapt.auto_compile` writes a different program format: programs are
 * not shared between the two, receipts are.
 */
export const PROGRAM_SCHEMA = 'openadapt.wrap_ts.program/v2'

/** Words that mean a save went wrong on most screens. A word already visible before Run 1's save is dropped. */
export const DEFAULT_ERROR_MARKERS: readonly string[] = [
    'error',
    'invalid',
    'failed',
    'required',
    'could not',
    'unable to',
    'not saved',
    'try again',
]

const ID_SUFFIXES = ['_id', '_code', '_key', '_no', '_num', '_number']
const ID_NAMES = new Set(['id', 'key', 'code', 'number'])
const TERMINAL_ACTIONS = new Set(['done', 'answer', 'infeasible', 'finish', 'terminate'])

/** Words on a reopened page that mean the record wasn't found. */
export const NOT_FOUND_MARKERS: readonly string[] = [
    'not found',
    'no record',
    'no records',
    'no results',
    'no matching',
    'does not exist',
    'no such',
]

/** The note codes autoCompile writes to the lease (settleOnce adds its own). */
export const LEASE_NOTES = {
    run1NoSave: 'run1_no_save',
    refused: 'refused_before_commit',
    readbackRefuted: 'readback_refuted',
    driftStopped: 'drift_stopped',
} as const

export type AutoRunOutcome = 'VERIFIED' | 'STOPPED' | 'DUPLICATE_SKIPPED'
export type Params = Record<string, string | number | boolean>

type MaybePromise<T> = T | Promise<T>

/**
 * What `reopenText` returns: the saved record's fields, or null when the
 * record isn't there. Key each field by the parameter its value comes from
 * (`name`, `email`) or by the selector the program fills (`#name`). A
 * parameter key is looked up first. A repaired field is looked up by its
 * parameter only, so key by parameter if fields may be repaired. Each
 * typed value is compared with its own field. Any other answer (page text,
 * say) is not evidence of the record and never confirms a save.
 */
export type Reopened = Record<string, string | number> | null

/**
 * What the compiler needs from a page. `goto` is optional; `reopenText` is
 * required for `VERIFIED` unless `requireReopen: false`.
 */
export interface Driver {
    goto?(url: string): MaybePromise<unknown>
    fill(target: string, value: string): MaybePromise<unknown>
    click(target: string): MaybePromise<unknown>
    /** The visible text of the page. */
    screenText(): MaybePromise<string>
    /** Open the saved record again (a detail page, an API read) and return its fields keyed by parameter or selector, or null. */
    reopenText?(params: Params): MaybePromise<Reopened>
    /** The page's HTML. Only `onDriftRepair` uses it, after masking. */
    html?(): MaybePromise<string>
}

/** The driver an agent gets in Run 1: the page's calls, plus `submit` for the one save. */
export interface RecordingDriver extends Driver {
    goto(url: string): Promise<unknown>
    fill(target: string, value: string): Promise<unknown>
    click(target: string): Promise<unknown>
    screenText(): Promise<string>
    /** Click the control that saves the record. Throws `CommitRejected` when the save may not be sent. */
    submit(target: string): Promise<void>
}

/** The Playwright `Page` methods `wrapPlaywrightPage` uses. */
export interface PageLike {
    goto(url: string): Promise<unknown>
    fill(selector: string, value: string, options?: { timeout?: number }): Promise<unknown>
    click(selector: string, options?: { timeout?: number }): Promise<unknown>
    innerText(selector: string, options?: { timeout?: number }): Promise<string>
    content?(): Promise<string>
}

/**
 * A `Driver` over a Playwright `Page`. `timeoutMs` is short on purpose: a
 * selector that no longer matches should stop the run quickly, not wait half
 * a minute. Pass `reopenText` (open the saved record, say in a new tab, and
 * return its fields keyed by parameter or selector) so the post-save check also reads the
 * reopened record;
 * without it the compiler stops before typing unless `requireReopen: false`.
 */
export function wrapPlaywrightPage(
    page: PageLike,
    options: { timeoutMs?: number; reopenText?: (params: Params) => Promise<Reopened> } = {},
): Driver {
    const timeout = options.timeoutMs ?? 5000
    const driver: Driver = {
        goto: (url) => page.goto(url),
        fill: (target, value) => page.fill(target, value, { timeout }),
        click: (target) => page.click(target, { timeout }),
        screenText: () => page.innerText('body', { timeout }),
    }
    if (page.content) driver.html = () => (page.content as () => Promise<string>).call(page)
    if (options.reopenText) driver.reopenText = options.reopenText
    return driver
}

export class CommitRejected extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'CommitRejected'
    }
}

/** One replayable step. A `fill` takes its value from `param` when set. */
export interface ProgramStep {
    op: 'goto' | 'fill' | 'click'
    target: string
    value: string | null
    param: string | null
    check: boolean
    /**
     * Set when `onDriftRepair` chose this step's selector. The reopened
     * record must then show the field under its parameter, on this replay and
     * every later one. Written only when true.
     */
    repaired?: boolean
}

/** A program compiled from one verified Run 1, as stored on disk. */
export interface CompiledProgram {
    schema: string
    workflow_id: string
    app: string
    steps: ProgramStep[]
    commit_target: string
    params: string[]
    item_key_fields: string[]
    error_markers: string[]
    check_reopened: boolean
    source_trace_sha256: string
    sha256: string
}

/** What `onBeforeCommit` sees before Run 1's save is sent. */
export interface StagedCard {
    workflowId: string
    app: string
    itemKey: string
    commitTarget: string
    /** Selector to the value typed into it. */
    fields: Record<string, string>
    /**
     * Selector to the parameter the compiler bound it to (`fieldParams`, or
     * the one parameter with its value), or null when none. The sign-off card
     * shows these bindings; it never guesses them again from the values.
     */
    bindings: Record<string, string | null>
    params: Params
    steps: ProgramStep[]
}

export interface AgentAction {
    type?: string
    action?: string
    target?: string
    selector?: string
    url?: string
    value?: string | number
    text?: string
    /** On a `click`: this click saves the record. */
    commit?: boolean
}

export interface AgentObservation {
    screenText: string
    step: number
}

export interface AgentTask {
    workflowId: string
    app: string
    params: Params
}

/** An agent that returns one action per call. Each `act` call counts as one agent call. */
export interface StepAgent {
    act(observation: AgentObservation, task: AgentTask, history: AgentAction[]): MaybePromise<AgentAction>
}

/** An agent that drives the page itself (a Playwright script, a Stagehand wrapper). Counts as one agent call. */
export type FunctionAgent = (driver: RecordingDriver, params: Params) => MaybePromise<unknown>

export type Agent = StepAgent | FunctionAgent

export interface AutoCompileOptions {
    workflowId: string
    app?: string
    /** Programs and the default lease live here. Default `.openadapt/auto_compile`. */
    cacheDir?: string
    /** The parameters that name the record. Default: the id-like ones, else all. */
    key?: string[]
    /** Sees the staged save in Run 1. Only `true` lets the save be sent. */
    onBeforeCommit?: (card: StagedCard) => MaybePromise<boolean>
    /** Selectors of the controls that save. In Run 1 a `click` on one goes through `submit`. */
    commitTargets?: readonly string[]
    /**
     * Selectors of controls that never save (a tab, a dropdown). Only these
     * clicks are sent outside `submit`; any other click is refused before it
     * reaches the page, in Run 1 and on replay. A click that never saves can
     * still choose a record (a row's Edit button), so a trace is compiled,
     * and a cached program replayed, only when each clicked control is also
     * in `reusableTargets`.
     */
    safeClickTargets?: readonly string[]
    /**
     * URLs that open the same page for every record (the new-record form).
     * A trace with a `goto` to any other URL is not compiled, and a cached
     * program that opens one stops before anything is done.
     */
    reusableUrls?: readonly string[]
    /**
     * Selectors that name the same control for every record: the new-record
     * form's fields, its tabs and its Save button. A selector can name one row
     * of a shared page (`#row-rowan input.email`, `#row-rowan .edit`) with
     * nothing in it that matches a parameter, so every filled field, every
     * clicked control and the Save control must be listed here, or the trace
     * is not compiled, a cached program stops before anything is done, and a
     * repair that proposes another selector is refused.
     */
    reusableTargets?: readonly string[]
    /**
     * Selector to the parameter its field holds (`{ '#email': 'email' }`),
     * for a field Run 1 may fill with an empty value. A typed value is bound
     * to the one parameter with that value, but an empty one says nothing
     * about which parameter it was, so without this it is bound to none and
     * the reopened record must give it by selector. A listed field must hold
     * that parameter's value, or Run 1's save is refused.
     */
    fieldParams?: Readonly<Record<string, string>>
    /**
     * Default true: `VERIFIED` needs the reopened record, so a driver without
     * `reopenText` stops before anything is typed. With false, the check reads
     * only the post-save screen and the receipt says `same_screen`, and a
     * cached program with a repaired field stops before anything is done.
     */
    requireReopen?: boolean
    /**
     * Called in Run 2..N when a `fill` before the save fails, with a masked
     * copy of the page (no field values). Return a new selector, using the
     * placeholders from the masked page, or null. The new selector is tried
     * once; it is written to the program only when the run ends `VERIFIED`.
     * Clicks are never repaired: a new click target could be the save control.
     * The new selector must be one of `reusableTargets`. One run repairs at
     * most one field: when a second fill fails the run stops before the save,
     * since two repaired fields could trade places. A repaired field is
     * checked under its parameter in the reopened record, on that run and on
     * every later replay, so with `requireReopen: false` a failed fill stops
     * the run before the save instead. In an `id`, `name`, `class` or `for`
     * on the masked page, only a whole value or class that `reusableTargets`,
     * `commitTargets` or `safeClickTargets` names for that attribute (and
     * tag, when the selector gives one) stays readable.
     */
    onDriftRepair?: (request: DriftRepairRequest) => MaybePromise<string | null | undefined>
    /**
     * Label texts written in your code (`'Email'`, `'Save'`) that `onDriftRepair`
     * may see as they are. Every other heading, table header, button, label,
     * `aria-label` and `placeholder` text reaches it as one placeholder,
     * since such text can be another record's data.
     */
    repairLabels?: readonly string[]
    /**
     * Parameter names written in your code (`['email', 'name']`) that
     * `onDriftRepair` may see as they are. Every other parameter reaches it as
     * `param_<n>` (n counting the sorted parameter names), since a runtime
     * parameter name can itself be a record code.
     */
    repairParamNames?: readonly string[]
    /** Ed25519 private key (PEM or KeyObject) that signs every receipt. Without it receipts carry a digest only. */
    signingKey?: SigningKey
    errorMarkers?: readonly string[]
    maxAgentSteps?: number
    /** Default: `RemoteWorkLease` when `OPENADAPT_LEASE_URL` is set, else a `FileWorkLease` under `cacheDir`. */
    lease?: WorkLease
    leaseTtlMs?: number
    /** How long to wait for another worker that holds the record. */
    leaseWaitMs?: number
    leasePollMs?: number
    settle?: SettleOptions
}

export interface AutoRunResult {
    outcome: AutoRunOutcome
    verified: boolean
    mode: 'cold' | 'warm'
    workflowId: string
    app: string
    itemKey: string
    agentCalls: number
    submits: number
    /** What happened, for logs on this computer. It may name a selector, a URL or the record. */
    reason: string
    /** A short code for `reason`, the only reason the receipt carries. */
    reasonCode: string
    receipt: Receipt
    compiled: boolean
    programPath: string | null
    programSha256: string | null
    settle: SettleResult | null
    /** Steps whose selector `onDriftRepair` replaced in this run. Saved to the program only when `VERIFIED`. */
    repaired: { stepIndex: number; from: string; to: string }[]
}

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

function escapeRegExp(text: string): string {
    return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

/** True when `value` appears in `text` as whole words, on case- and space-folded text. */
export function shows(value: string, text: string): boolean {
    const needle = normalizeText(value)
    if (!needle) return false
    return new RegExp(`(?<![\\p{L}\\p{M}\\p{N}_])${escapeRegExp(needle)}(?![\\p{L}\\p{M}\\p{N}_])`, 'u').test(
        normalizeText(text),
    )
}

function markersIn(text: string, markers: readonly string[]): string[] {
    return markers.filter((m) => shows(m, text))
}

function keyFields(params: Params, key: string[] | undefined): string[] {
    if (key !== undefined) {
        const missing = key.filter((k) => !(k in params))
        if (missing.length) throw new Error(`key fields not in params: ${missing.join(', ')}`)
        return [...key]
    }
    const names = Object.keys(params).sort()
    const idish = names.filter((k) => {
        const low = k.toLowerCase()
        return ID_NAMES.has(low) || ID_SUFFIXES.some((s) => low.endsWith(s))
    })
    return idish.length ? idish : names
}

function errorText(err: unknown): string {
    if (err instanceof Error) return `${err.name}: ${err.message.split('\n')[0]}`
    return String(err)
}

function programBody(p: Omit<CompiledProgram, 'sha256'>): Omit<CompiledProgram, 'sha256'> {
    return {
        schema: p.schema,
        workflow_id: p.workflow_id,
        app: p.app,
        steps: p.steps.map((s) => ({
            op: s.op,
            target: s.target,
            value: s.value,
            param: s.param,
            check: s.check,
            ...(s.repaired === true ? { repaired: true } : {}),
        })),
        commit_target: p.commit_target,
        params: [...p.params],
        item_key_fields: [...p.item_key_fields],
        error_markers: [...p.error_markers],
        check_reopened: p.check_reopened,
        source_trace_sha256: p.source_trace_sha256,
    }
}

/** Check a loaded program's schema and SHA-256. Throws when either is wrong. */
export function parseProgram(raw: unknown): CompiledProgram {
    if (!raw || typeof raw !== 'object') throw new TypeError('a program is an object')
    const r = raw as CompiledProgram
    if (r.schema !== PROGRAM_SCHEMA) throw new TypeError(`not an auto-compile program: ${JSON.stringify(r.schema)}`)
    const steps = (r.steps as unknown[]).map((s): ProgramStep => {
        const step = s as Record<string, unknown>
        const op = String(step.op)
        if (op !== 'goto' && op !== 'fill' && op !== 'click') throw new TypeError(`unknown step op ${op}`)
        return {
            op,
            target: String(step.target),
            value: step.value === null || step.value === undefined ? null : String(step.value),
            param: step.param === null || step.param === undefined ? null : String(step.param),
            check: Boolean(step.check),
            ...(step.repaired === true ? { repaired: true } : {}),
        }
    })
    const body = programBody({
        schema: PROGRAM_SCHEMA,
        workflow_id: String(r.workflow_id),
        app: String(r.app),
        steps,
        commit_target: String(r.commit_target),
        params: r.params.map(String),
        item_key_fields: r.item_key_fields.map(String),
        error_markers: r.error_markers.map(String),
        check_reopened: Boolean(r.check_reopened),
        source_trace_sha256: String(r.source_trace_sha256),
    })
    const digest = sha256Hex(canonicalJson(body))
    if (digest !== r.sha256) throw new Error('program file was changed after it was compiled')
    if (body.steps.some((s) => s.op === 'click' && s.target === body.commit_target)) {
        throw new Error('the program clicks the save control before the save; replaying it would save twice')
    }
    if (body.steps.some((s) => s.repaired === true) && !body.check_reopened) {
        // A saved repair always sets check_reopened: the screen can't tell which field a repaired value landed in.
        throw new Error('the program has a repaired field but does not read the reopened record')
    }
    return { ...body, sha256: digest }
}

/**
 * One filled field the post-save check looks for. `keys` are the names the
 * reopened record may give it, tried in order: the parameter the value came
 * from, then the selector. The first key the record has is compared.
 */
interface ExpectedField {
    /** For messages: the selector the program knows the field by. */
    name: string
    value: string
    keys: string[]
}

/**
 * The names a reopened record may give a filled field: the parameter its
 * value came from, then the program's selector. A repaired field has only
 * its parameter, in the run that repaired it and in every replay of the
 * program it was saved to (the step keeps `repaired: true`). The selector a
 * repair chose is the repair's guess, so a record read by that selector
 * agrees with it whatever field it lands in; it never counts.
 */
function fieldKeys(param: string | null, programTarget: string, repaired: boolean): string[] {
    if (repaired) return param ? [param] : []
    return param ? [param, programTarget] : [programTarget]
}

/**
 * The post-save check: the typed values on screen, none of the error words.
 * One read passes only when every check holds on every surface it reads.
 *
 * `expected` holds every filled field, emptied ones included. The post-save
 * screen is text, so it is checked for the non-empty values and the error
 * words. The reopened record must come back as fields keyed by parameter or
 * by selector: every expected field must be there under one of its keys and
 * equal its value, so a field Run 2 cleared must be empty in the record too.
 * Null refutes the save; text or anything else is not evidence and doesn't
 * pass.
 */
class ScreenCheck {
    passed = false
    refuted = false
    reason = 'not run'

    constructor(
        readonly expected: readonly ExpectedField[],
        readonly markers: readonly string[],
        readonly reopen: (() => Promise<unknown>) | null,
    ) {}

    get checkedHow(): CheckedHow {
        return this.reopen ? 'reopened' : 'same_screen'
    }

    async read(screen: () => Promise<string>): Promise<ReadBack> {
        const shown = this.expected.filter((f) => normalizeText(f.value) !== '')
        let held = 0
        let total = 0
        const problems: string[] = []
        let refuted = false
        const readSafely = async (read: () => Promise<unknown>): Promise<{ value: unknown; why: string }> => {
            try {
                return { value: await read(), why: '' }
            } catch (err) {
                return { value: undefined, why: errorText(err) }
            }
        }

        const post = await readSafely(screen)
        total += shown.length + 1
        if (typeof post.value !== 'string') {
            problems.push(`post_save_screen: unreadable (${post.why || 'read returned no text'})`)
        } else {
            for (const f of shown) {
                if (shows(f.value, post.value)) held += 1
                else {
                    refuted = true
                    problems.push(`post_save_screen:${f.name} not shown`)
                }
            }
            const found = markersIn(post.value, this.markers)
            if (found.length) {
                refuted = true
                problems.push(`post_save_screen: error text ${found.join(', ')}`)
            } else held += 1
        }

        if (this.reopen) {
            const { value, why } = await readSafely(this.reopen)
            total += this.expected.length + 1
            if (value === null) {
                refuted = true
                problems.push('reopened: the record was not found')
            } else if (value !== undefined && typeof value === 'object' && !Array.isArray(value)) {
                const record = value as Record<string, unknown>
                held += 1 // a record came back, so it exists
                // One stored field is evidence for one filled field: two fields read from one key
                // would pass when the store kept only one of them.
                const used = new Map<string, string>()
                for (const f of this.expected) {
                    const key = f.keys.find((k) => Object.hasOwn(record, k))
                    const got = key === undefined ? undefined : record[key]
                    const other = key === undefined ? undefined : used.get(key)
                    if (key !== undefined) used.set(key, f.name)
                    const same =
                        (typeof got === 'string' || typeof got === 'number') &&
                        normalizeText(String(got)) === normalizeText(f.value)
                    if (other !== undefined) {
                        problems.push(`reopened:${f.name} and ${other} are both read from ${key}, so one stored field can't confirm both`)
                    } else if (same) held += 1
                    else {
                        refuted = true
                        problems.push(
                            got === undefined
                                ? `reopened:${f.name} is not in the record (looked for ${f.keys.join(', ')})`
                                : `reopened:${f.name} holds a different value`,
                        )
                    }
                }
            } else if (typeof value === 'string') {
                problems.push(
                    "reopened: text can't tie a value to its field or to the record (a \"not found\" page can show the " +
                        'id); reopenText must return the fields keyed by parameter or selector',
                )
            } else {
                problems.push(`reopened: unreadable (${why || 'read returned nothing'})`)
            }
        }
        if (shown.length === 0) {
            // "No error text" alone proves nothing.
            total += 1
            problems.push('no typed value to look for')
        }
        this.passed = problems.length === 0
        this.refuted = refuted
        this.reason = `${held}/${total} checks held` + (problems.length ? `; failed: ${problems.join('; ')}` : '')
        // A screen that refutes the check doesn't show the record is absent:
        // the save may have landed wrong. So never ABSENT, only PRESENT or UNKNOWN.
        return this.passed ? 'PRESENT' : 'UNKNOWN'
    }
}

/** Tokens in a URL's path, query or fragment that look like a record id: all digits, or a long token with a digit. */
function recordLikeTokens(target: string): string[] {
    let rest = target
    try {
        const url = new URL(target)
        rest = `${url.pathname}${url.search}${url.hash}`
    } catch {
        // Not an absolute URL: look at all of it.
    }
    return (rest.match(/[A-Za-z0-9]+/g) ?? []).filter((t) => /\d/.test(t) && (/^\d+$/.test(t) || t.length >= 6))
}

/** Why `params` can't go into a receipt, or null. Checked before anything is claimed or typed. */
function badParams(params: Params): string | null {
    for (const [k, v] of Object.entries(params)) {
        if (typeof v === 'number' && !Number.isFinite(v)) return `parameter ${k} is not a finite number`
        if (typeof v !== 'string' && typeof v !== 'number' && typeof v !== 'boolean') return `parameter ${k} is a ${typeof v}`
    }
    try {
        canonicalJson(params)
    } catch (err) {
        return (err as Error).message
    }
    return null
}

let warnedUnsigned = false

// ---------------------------------------------------------------------------
// the compiler
// ---------------------------------------------------------------------------

interface ResultFields {
    itemKey: string
    reason: string
    /** The receipt's reason: a short code, never a value, selector or URL. */
    code: string
    params: Params
    agentCalls?: number
    settle?: SettleResult | null
    checkedHow?: CheckedHow
    refuted?: boolean
    compiled?: boolean
    program?: CompiledProgram | null
    programPath?: string | null
    repaired?: { stepIndex: number; from: string; to: string }[]
}

export class AutoCompiler {
    readonly agent: Agent
    readonly workflowId: string
    readonly app: string
    readonly cacheDir: string
    private readonly options: AutoCompileOptions
    private readonly signingKey: KeyObject | undefined

    constructor(agent: Agent, options: AutoCompileOptions) {
        if (!options.workflowId?.trim()) throw new RangeError('workflowId must not be empty')
        const both = (options.commitTargets ?? []).filter((t) => options.safeClickTargets?.includes(t))
        if (both.length) throw new RangeError(`a control can't both save and never save: ${both.join(', ')}`)
        this.agent = agent
        this.options = options
        this.workflowId = options.workflowId
        this.app = options.app ?? 'app'
        this.cacheDir = options.cacheDir ?? join('.openadapt', 'auto_compile')
        // A bad key must show up now, not after a record was saved.
        this.signingKey = options.signingKey === undefined ? undefined : loadSigningKey(options.signingKey)
    }

    get programPath(): string {
        const name = sha256Hex(`${this.app}\n${this.workflowId}`).slice(0, 32)
        return join(this.cacheDir, 'programs', `${name}.json`)
    }

    /** The cached program, or null. A damaged or changed file throws. */
    async loadProgram(): Promise<CompiledProgram | null> {
        let text: string
        try {
            text = await readFile(this.programPath, 'utf8')
        } catch (err) {
            if ((err as NodeJS.ErrnoException).code === 'ENOENT') return null
            throw err
        }
        return parseProgram(JSON.parse(text))
    }

    private async saveProgram(program: CompiledProgram): Promise<string> {
        const path = this.programPath
        await mkdir(join(this.cacheDir, 'programs'), { recursive: true })
        const tmp = `${path}.${process.pid}.${randomUUID()}.tmp`
        const fh = await open(tmp, 'wx')
        try {
            // canonicalJson sorts the keys; parse and indent it for people.
            await fh.writeFile(`${JSON.stringify(JSON.parse(canonicalJson(program)), null, 2)}\n`, 'utf8')
            await fh.sync()
        } finally {
            await fh.close()
        }
        await rename(tmp, path)
        return path
    }

    private newLease(): WorkLease {
        if (this.options.lease) return this.options.lease
        const ttlMs = this.options.leaseTtlMs ?? 60_000
        const url = process.env.OPENADAPT_LEASE_URL?.trim()
        if (url) return new RemoteWorkLease(url, { apiKey: process.env.OPENADAPT_API_KEY || null, ttlMs })
        return new FileWorkLease(join(this.cacheDir, 'lease'), { ttlMs })
    }

    /**
     * Run 2..N when a program is cached for this workflow, else Run 1. Throws
     * a `TypeError`, before anything is claimed or typed, when a parameter
     * can't go into the receipt (NaN, Infinity, an object).
     */
    async run(driver: Driver, params: Params): Promise<AutoRunResult> {
        params = { ...params }
        const bad = badParams(params)
        if (bad !== null) throw new TypeError(`${bad}; nothing was done`)
        let program: CompiledProgram | null
        try {
            program = await this.loadProgram()
        } catch (err) {
            return this.result('STOPPED', 'warm', {
                itemKey: '',
                reason: `cached program can't be used: ${errorText(err)}`,
                code: 'program_unusable',
                params,
            })
        }
        return program === null ? this.cold(driver, params) : this.warm(driver, params, program)
    }

    private get requireReopen(): boolean {
        return this.options.requireReopen ?? true
    }

    private cannotReopen(mode: 'cold' | 'warm', itemKey: string, params: Params, program?: CompiledProgram): AutoRunResult {
        return this.result('STOPPED', mode, {
            itemKey,
            reason:
                "this driver can't reopen the saved record, and a success screen alone can't show a value " +
                'the store dropped; give the driver reopenText (wrapPlaywrightPage(page, { reopenText })) ' +
                'or pass requireReopen: false; nothing was done',
            code: 'no_reopen',
            params,
            program,
        })
    }

    private isSafeClick(target: string): boolean {
        return this.options.safeClickTargets?.includes(target) ?? false
    }

    private isReusableTarget(target: string): boolean {
        return this.options.reusableTargets?.includes(target) ?? false
    }

    private isReusableUrl(url: string): boolean {
        return this.options.reusableUrls?.includes(url) ?? false
    }

    // -- lease ----------------------------------------------------------------
    private async claim(lease: WorkLease, itemKey: string): Promise<LeaseClaim> {
        let claim = await lease.claim(this.app, itemKey)
        // Another worker holds the record, maybe with its save in flight. Wait
        // for it to end: a commit means skip, a release means ours to do. A
        // save left uncertain keeps it held until a person resolves it, so the
        // wait runs out and this run stops.
        if (claim.decision === 'WAIT' || claim.decision === 'HELD_UNCERTAIN') {
            await waitForItem(lease, this.app, itemKey, {
                timeoutMs: this.options.leaseWaitMs ?? 30_000,
                pollMs: this.options.leasePollMs ?? 250,
            })
            claim = await lease.claim(this.app, itemKey)
        }
        return claim
    }

    /** A lease and a claim on the item, or the result that stops the run. */
    private async claimOrStop(
        mode: 'cold' | 'warm',
        itemKey: string,
        params: Params,
        program?: CompiledProgram,
    ): Promise<{ lease: WorkLease; claim: LeaseClaim } | AutoRunResult> {
        const stop = (reason: string, code: string, outcome: AutoRunOutcome = 'STOPPED') =>
            this.result(outcome, mode, { itemKey, reason, code, params, program })
        if (!itemKey) return stop('every key field is empty, so the record has no key; nothing was done', 'no_item_key')
        let lease: WorkLease
        let claimed: LeaseClaim
        try {
            lease = this.newLease()
            if (itemKey.startsWith('json:')) {
                // Upgrade safety: an older worker joined multi-part keys with `|` even when a
                // component contained `|`. Check that legacy key before claiming so an upgraded
                // worker never double-saves a record already committed or held under the old format.
                const parts = JSON.parse(itemKey.slice(5)) as string[]
                const legacyKey = parts.join('|')
                const legacy = await lease.status(this.app, legacyKey)
                if (legacy && (legacy.state === 'COMMITTED' || legacy.state === 'PENDING' || legacy.uncertain)) {
                    return stop(
                        `an existing lease record (${legacy.state}${legacy.uncertain ? ', uncertain' : ''}) matches the legacy key format; hold for reconciliation`,
                        'legacy_lease_conflict',
                    )
                }
            }
            claimed = await this.claim(lease, itemKey)
        } catch (err) {
            if (err instanceof LeaseConfigError) return stop(`the work lease is not set up: ${err.message}`, 'lease_not_set_up')
            if (err instanceof LeaseUnavailable || (err as NodeJS.ErrnoException)?.code) {
                return stop(`the work lease could not be reached (${(err as Error).message}); nothing was done`, 'lease_unreachable')
            }
            throw err
        }
        if (isGranted(claimed)) return { lease, claim: claimed }
        if (claimed.decision === 'SKIP_COMMITTED') {
            return stop('this record was already saved; nothing was done', 'duplicate', 'DUPLICATE_SKIPPED')
        }
        return stop(`record is held by ${claimed.record?.holder ?? '?'} (${claimed.decision}); nothing was done`, 'held_elsewhere')
    }

    private settleOptions(): SettleOptions {
        return { initialDelayMs: 500, maxPolls: 4, budgetMs: 15_000, ...this.options.settle }
    }

    /**
     * `settleOnce`, never throwing. A lease call that throws before the click
     * means nothing was sent; one that throws after it (settleOnce catches
     * those, but a custom lease may not) still leaves `dispatched: true`, so
     * the receipt can't say a sent save was blocked.
     */
    private async settle(
        click: () => Promise<unknown>,
        readBack: () => Promise<ReadBack>,
        lease: WorkLease,
        claim: LeaseClaim,
    ): Promise<SettleResult> {
        let dispatched = false
        try {
            return await settleOnce({
                submit: async () => {
                    dispatched = true
                    return click()
                },
                readBack,
                lease,
                claim,
                options: this.settleOptions(),
            })
        } catch (err) {
            return {
                outcome: dispatched ? 'COMPLETED_UNVERIFIED' : 'WAIT',
                reason: `the lease failed ${dispatched ? 'after' : 'before'} the save (${errorText(err)})`,
                submits: dispatched ? 1 : 0,
                dispatched,
                submitStatus: dispatched ? 'UNKNOWN' : null,
                readBacks: [],
                delaysMs: [],
                leaseCommitted: false,
            }
        }
    }

    // -- Run 1 ----------------------------------------------------------------
    private async cold(driver: Driver, params: Params): Promise<AutoRunResult> {
        let fields: string[]
        let itemKey: string
        try {
            fields = keyFields(params, this.options.key)
            itemKey = canonicalItemKey(...(fields.map((k) => params[k]) as (string | null | undefined)[]))
        } catch (err) {
            return this.result('STOPPED', 'cold', { itemKey: '', reason: (err as Error).message, code: 'bad_key', params })
        }
        if (this.requireReopen && !driver.reopenText) return this.cannotReopen('cold', itemKey, params)
        const got = await this.claimOrStop('cold', itemKey, params)
        if (!('claim' in got)) return got
        const { lease, claim } = got

        const markersAll = this.options.errorMarkers ?? DEFAULT_ERROR_MARKERS
        const steps: ProgramStep[] = []
        let rejected = false
        let commitTarget = ''
        let check: ScreenCheck | null = null
        let settled: SettleResult | null = null
        const commitTargets = this.options.commitTargets
        // Set synchronously when submit starts, so two saves can't both pass the guard.
        let sealed = false
        // An action tried while the save was being decided: the save is cancelled.
        let interfered = false
        // Set once the run's result is being decided: nothing more reaches the page.
        let finished = false
        let inflight = 0
        // Every call the agent started, so the result waits for the ones it didn't await.
        const started = new Set<Promise<unknown>>()
        const closed = () => {
            if (finished) throw new CommitRejected('the run is over; nothing more is done')
            if (rejected) throw new CommitRejected('the save was refused; the run is over')
            if (settled !== null) {
                // Anything after the save would compile into the steps before it.
                rejected = true
                throw new CommitRejected('the save was sent; nothing more is done in this run')
            }
            if (sealed) {
                interfered = true
                throw new CommitRejected('the save is being decided; no other action runs meanwhile')
            }
        }
        const recorded = <T>(fn: () => Promise<T>): Promise<T> => {
            const p = fn()
            started.add(p)
            void p.then(
                () => started.delete(p),
                () => started.delete(p),
            )
            return p
        }
        const track = async <T>(fn: () => Promise<T>): Promise<T> => {
            inflight += 1
            try {
                return await fn()
            } finally {
                inflight -= 1
            }
        }

        const submit = async (target: string): Promise<void> => {
            // Everything up to the first await runs at once, so a second call sees `sealed`.
            if (finished) throw new CommitRejected('the run is over; nothing more is done')
            if (sealed || settled !== null) {
                interfered = true
                rejected = true
                throw new CommitRejected('a second save in one run is refused')
            }
            closed()
            sealed = true
            if (inflight > 0) {
                rejected = true
                throw new CommitRejected('another action was still running when the save was asked for; the save was not sent')
            }
            if (steps.some((s) => s.op === 'click' && s.target === target)) {
                rejected = true
                throw new CommitRejected(`${target} was already clicked as a control that never saves; the save was not sent`)
            }
            // The card and the check are frozen here: nothing can change the staged steps from now on.
            const frozen = steps.map((s) => ({ ...s }))
            const staged: Record<string, string> = {}
            for (const s of frozen) {
                if (s.op !== 'fill') continue
                if (Object.hasOwn(staged, s.target) && staged[s.target] !== (s.value ?? '')) {
                    // The first value would be lost and never checked.
                    rejected = true
                    throw new CommitRejected(`${s.target} was filled twice with different values; the save was not sent`)
                }
                staged[s.target] = s.value ?? ''
            }
            const bindings = new Map<string, string | null>()
            for (const [target, value] of Object.entries(staged)) {
                const bound = this.boundParam(target, value, params)
                if (typeof bound === 'object' && bound !== null) {
                    rejected = true
                    throw new CommitRejected(`${bound.refused}; the save was not sent`)
                }
                const twice = [...bindings].find(([, p]) => bound !== null && p === bound)
                if (twice) {
                    // One stored value can then confirm both fields, and a replay can't tell them apart.
                    rejected = true
                    throw new CommitRejected(`${twice[0]} and ${target} both hold ${bound}; the save was not sent`)
                }
                bindings.set(target, bound)
            }
            const expected = Object.entries(staged).map(
                ([target, value]): ExpectedField => ({ name: target, value, keys: fieldKeys(bindings.get(target) ?? null, target, false) }),
            )
            const card: StagedCard = {
                workflowId: this.workflowId,
                app: this.app,
                itemKey,
                commitTarget: target,
                fields: { ...staged },
                bindings: Object.fromEntries(bindings),
                params: { ...params },
                steps: frozen.map((s) => ({ ...s })),
            }
            const hook = this.options.onBeforeCommit
            if (hook) {
                let ok: unknown
                try {
                    ok = await hook(card)
                } catch (err) {
                    rejected = true
                    throw new CommitRejected(`onBeforeCommit failed (${errorText(err)}); the save was not sent`)
                }
                if (ok !== true) {
                    rejected = true
                    throw new CommitRejected('onBeforeCommit refused the save')
                }
            }
            if (interfered || finished) {
                rejected = true
                throw new CommitRejected('the agent acted while the save was being decided; the save was not sent')
            }
            let before: string
            try {
                before = await driver.screenText()
                if (typeof before !== 'string') throw new TypeError('screenText did not return text')
            } catch {
                rejected = true
                throw new CommitRejected('the screen could not be read before the save')
            }
            if (interfered || finished) {
                rejected = true
                throw new CommitRejected('the agent acted while the save was being decided; the save was not sent')
            }
            const already = new Set(markersIn(before, markersAll))
            const reopen = driver.reopenText
            check = new ScreenCheck(
                expected,
                markersAll.filter((m) => !already.has(m)),
                reopen ? async () => reopen.call(driver, { ...params }) : null,
            )
            commitTarget = target
            const screenCheck = check
            settled = await this.settle(
                async () => driver.click(target),
                () => screenCheck.read(async () => driver.screenText()),
                lease,
                claim,
            )
        }

        const recorder: RecordingDriver = {
            goto: (url) =>
                recorded(async () => {
                    closed()
                    if (!driver.goto) throw new TypeError('this driver has no goto')
                    return track(async () => {
                        const out = await (driver.goto as (u: string) => MaybePromise<unknown>)(url)
                        steps.push({ op: 'goto', target: String(url), value: null, param: null, check: false })
                        return out
                    })
                }),
            fill: (target, value) =>
                recorded(async () => {
                    closed()
                    return track(async () => {
                        const out = await driver.fill(target, String(value))
                        steps.push({ op: 'fill', target: String(target), value: String(value), param: null, check: false })
                        return out
                    })
                }),
            click: (target) =>
                recorded(async () => {
                    const t = String(target)
                    if (commitTargets?.includes(t)) return submit(t)
                    closed()
                    if (!this.isSafeClick(t)) {
                        // It may be another selector for Save. Only a gated submit saves, so it is never sent.
                        throw new CommitRejected(
                            `${t} is not in commitTargets or safeClickTargets, so it might save outside the gate; the click was not sent`,
                        )
                    }
                    return track(async () => {
                        const out = await driver.click(t)
                        steps.push({ op: 'click', target: t, value: null, param: null, check: false })
                        return out
                    })
                }),
            screenText: async () => driver.screenText(),
            submit: (target) => recorded(() => submit(String(target))),
        }

        const calls = { n: 0 }
        let agentError: unknown = null
        const alive = keepAlive(lease, claim)
        try {
            await this.driveAgent(recorder, params, calls)
        } catch (err) {
            agentError = err
        }
        try {
            // A call the agent didn't await may still be saving: decide only once every one has ended.
            while (started.size) await Promise.allSettled([...started])
        } finally {
            finished = true
            await alive.stop()
        }

        // TypeScript can't see the assignments inside `submit`.
        const done = settled as SettleResult | null
        const screen = check as ScreenCheck | null
        if (done === null || screen === null) {
            await this.quietly(() => lease.release(claim, { note: rejected ? LEASE_NOTES.refused : LEASE_NOTES.run1NoSave }))
            let reason: string
            let code: string
            if (rejected) {
                reason = 'the save was refused before it was sent'
                code = 'save_refused'
            } else if (agentError !== null) {
                reason = `agent stopped before a save: ${errorText(agentError)}`
                code = 'agent_stopped'
            } else {
                reason = 'agent finished without a save'
                code = 'no_save'
            }
            if (agentError instanceof CommitRejected) reason += ` (${agentError.message})`
            return this.result('STOPPED', 'cold', { itemKey, reason, code, params, agentCalls: calls.n })
        }
        if (!this.confirmed(done, screen)) {
            return this.unconfirmed(done, screen, 'cold', itemKey, params, calls.n, lease, claim)
        }
        if (rejected || agentError !== null) {
            // The save landed and was checked, but the agent did more after it.
            // Don't compile a trace that isn't one save.
            const why = rejected ? 'the agent acted after the save' : errorText(agentError)
            return this.result('VERIFIED', 'cold', {
                itemKey,
                reason: `saved and checked (${screen.reason}); not compiled: ${why}`,
                code: 'verified_not_compiled',
                params,
                agentCalls: calls.n,
                settle: done,
                checkedHow: screen.checkedHow,
            })
        }
        const compiled = this.compile(steps, commitTarget, params, fields, screen)
        const verified = { itemKey, params, agentCalls: calls.n, settle: done, checkedHow: screen.checkedHow }
        if (typeof compiled === 'string') {
            return this.result('VERIFIED', 'cold', {
                ...verified,
                reason: `saved and checked (${screen.reason}); not compiled: ${compiled}`,
                code: 'verified_not_compiled',
            })
        }
        let path: string
        try {
            path = await this.saveProgram(compiled)
        } catch (err) {
            // The record is saved and the lease committed: the receipt must say so, cache or no cache.
            return this.result('VERIFIED', 'cold', {
                ...verified,
                reason: `saved and checked (${screen.reason}); compiled, but the program could not be cached: ${errorText(err)}`,
                code: 'verified_cache_failed',
            })
        }
        return this.result('VERIFIED', 'cold', {
            ...verified,
            reason: `saved and checked (${screen.reason}); compiled`,
            code: 'verified_compiled',
            compiled: true,
            program: compiled,
            programPath: path,
        })
    }

    private async driveAgent(recorder: RecordingDriver, params: Params, calls: { n: number }): Promise<void> {
        const agent = this.agent
        if (typeof agent === 'function') {
            calls.n += 1
            await agent(recorder, { ...params })
            return
        }
        const task: AgentTask = { workflowId: this.workflowId, app: this.app, params: { ...params } }
        const history: AgentAction[] = []
        const max = this.options.maxAgentSteps ?? 50
        for (let step = 0; step < max; step++) {
            const observation: AgentObservation = { screenText: await recorder.screenText(), step }
            calls.n += 1
            const action = await agent.act(observation, task, [...history])
            const kind = String(action?.type ?? action?.action ?? '').toLowerCase()
            if (TERMINAL_ACTIONS.has(kind)) return
            const target = action.target ?? action.selector ?? action.url
            if (target === undefined || target === null) throw new TypeError(`action ${JSON.stringify(kind)} has no target`)
            if (kind === 'goto' || kind === 'navigate') await recorder.goto(String(target))
            else if (kind === 'fill' || kind === 'type') await recorder.fill(String(target), String(action.value ?? action.text ?? ''))
            else if (kind === 'submit' || (kind === 'click' && action.commit)) await recorder.submit(String(target))
            else if (kind === 'click') await recorder.click(String(target))
            else throw new TypeError(`unknown action type ${JSON.stringify(kind)}`)
            history.push(action)
        }
        throw new Error(`agent did not finish in ${max} steps`)
    }

    /**
     * The parameter a filled field holds: the one `fieldParams` names, else
     * the one parameter whose value was typed, else null (an empty value, or
     * one that matches no single parameter). `{ refused }` when `fieldParams`
     * names a parameter the field doesn't hold.
     */
    private boundParam(target: string, value: string, params: Params): string | null | { refused: string } {
        const declared = this.options.fieldParams
        if (declared && Object.hasOwn(declared, target)) {
            const p = declared[target] as string
            if (!Object.hasOwn(params, p)) return { refused: `fieldParams binds ${target} to ${p}, which is not a parameter` }
            if (String(params[p]) !== value) return { refused: `fieldParams binds ${target} to ${p}, but it was filled with another value` }
            return p
        }
        if (!normalizeText(value)) return null
        const sources = Object.keys(params).filter((k) => String(params[k]) === value)
        return sources.length === 1 ? (sources[0] as string) : null
    }

    /**
     * The program for a verified Run 1, or why it can't be one. A program must
     * replay to the next record, so a trace is not compiled when Run 2 would
     * repeat anything of Run 1's record: a typed value no single parameter
     * explains (a formatted or combined value, or one the agent made up), a
     * parameter with a value that no step types, a `goto` outside
     * `reusableUrls`, or a URL or selector that holds a parameter value.
     */
    private compile(
        steps: ProgramStep[],
        commitTarget: string,
        params: Params,
        keyNames: string[],
        check: ScreenCheck,
    ): CompiledProgram | string {
        const unsafe = this.unsafeStep(steps, commitTarget)
        if (unsafe !== null) return unsafe
        const valued = Object.keys(params)
            .filter((k) => normalizeText(String(params[k])) !== '')
            .sort()
        const holdsValue = (text: string): string | undefined => valued.find((k) => shows(String(params[k]), text))
        for (const target of [...steps.map((s) => s.target), commitTarget]) {
            const k = holdsValue(target)
            if (k !== undefined) return `the selector or URL ${JSON.stringify(target)} holds the value of ${k}, so a replay would act on Run 1's record`
        }
        const out: ProgramStep[] = []
        const bound = new Set<string>()
        for (const step of steps) {
            if (step.op !== 'fill') {
                out.push({ ...step })
                continue
            }
            const value = step.value ?? ''
            const source = this.boundParam(step.target, value, params)
            if (typeof source === 'object' && source !== null) return source.refused
            if (source === null && normalizeText(value) === '') {
                // An empty fill clears the field; it says nothing about which parameter it was, so it binds none.
                out.push({ op: 'fill', target: step.target, value, param: null, check: false })
                continue
            }
            if (source === null) {
                const sources = Object.keys(params).filter((k) => String(params[k]) === value)
                return sources.length > 1
                    ? `the value typed into ${step.target} matches several parameters (${sources.sort().join(', ')})`
                    : `the value typed into ${step.target} is not one parameter's value, so a replay would type Run 1's value; pass it as a parameter`
            }
            if (bound.has(source)) return `${source} is typed into two fields, so one stored value could confirm both`
            bound.add(source)
            out.push({ op: 'fill', target: step.target, value: null, param: source, check: true })
        }
        const untyped = valued.filter((k) => !bound.has(k))
        if (untyped.length) return `${untyped.join(', ')} ${untyped.length > 1 ? 'were' : 'was'} not typed into any field, so a replay couldn't use ${untyped.length > 1 ? 'them' : 'it'}`
        const trace = [...steps.map((s) => ({ ...s })), { op: 'submit', target: commitTarget }]
        const body = programBody({
            schema: PROGRAM_SCHEMA,
            workflow_id: this.workflowId,
            app: this.app,
            steps: out,
            commit_target: commitTarget,
            params: Object.keys(params).sort(),
            item_key_fields: keyNames,
            error_markers: [...check.markers],
            check_reopened: check.reopen !== null,
            source_trace_sha256: sha256Hex(canonicalJson(trace)),
        })
        return { ...body, sha256: sha256Hex(canonicalJson(body)) }
    }

    /**
     * Why these steps can't be replayed on another record, or null. Checked
     * when compiling and again on every replay, so a program cached before an
     * option changed, or written elsewhere, is held to the same rules.
     */
    private unsafeStep(steps: readonly ProgramStep[], commitTarget: string): string | null {
        if (!this.isReusableTarget(commitTarget)) {
            return `the Save control ${JSON.stringify(commitTarget)} is not in reusableTargets, so a replay could save another record's row`
        }
        const filled = new Set<string>()
        const typed = new Set<string>()
        for (const step of steps) {
            if (step.op === 'fill') {
                if (!this.isReusableTarget(step.target)) {
                    return `the field ${JSON.stringify(step.target)} is not in reusableTargets, so a replay could write into another record's row`
                }
                if (filled.has(step.target)) {
                    return `the field ${JSON.stringify(step.target)} is filled twice, so one value would overwrite the other`
                }
                filled.add(step.target)
                if (step.param !== null && typed.has(step.param)) {
                    return `${step.param} is typed into two fields, so one stored value could confirm both`
                }
                if (step.param !== null) typed.add(step.param)
            }
            if (step.op === 'click' && step.target === commitTarget) return `the steps click the save control ${commitTarget} before the save`
            if (step.op === 'click' && !this.isSafeClick(step.target)) {
                return `the steps click ${JSON.stringify(step.target)}, which is not in safeClickTargets, so it might save outside the gate`
            }
            if (step.op === 'click' && !this.isReusableTarget(step.target)) {
                // A click that never saves can still pick a record (a row's Edit button): the fills and
                // Save after it would then change Run 1's record.
                return `the steps click ${JSON.stringify(step.target)}, which is not in reusableTargets, so a replay could open Run 1's record for editing`
            }
            if (step.op === 'goto' && !this.isReusableUrl(step.target)) {
                return `the URL ${JSON.stringify(step.target)} is not in reusableUrls, so a replay could open Run 1's record`
            }
            if (step.op === 'goto' && recordLikeTokens(step.target).length) {
                return `the URL ${JSON.stringify(step.target)} looks like it names one record, so a replay would open Run 1's record`
            }
        }
        return null
    }

    // -- Run 2..N ---------------------------------------------------------------
    private async warm(driver: Driver, params: Params, program: CompiledProgram): Promise<AutoRunResult> {
        const stopBefore = (reason: string, code: string, itemKey = '') =>
            this.result('STOPPED', 'warm', { itemKey, reason: `${reason}; nothing was done`, code, params, program })
        const given = Object.keys(params).sort()
        if (given.join('\n') !== [...program.params].sort().join('\n')) {
            return stopBefore(`params ${JSON.stringify(given)} don't match the program's ${JSON.stringify(program.params)}`, 'params_mismatch')
        }
        // A parameter with a value that no step types would be dropped without a word.
        const typed = new Set(program.steps.filter((s) => s.op === 'fill' && s.param).map((s) => s.param as string))
        const dropped = given.filter((k) => !typed.has(k) && normalizeText(String(params[k])) !== '')
        if (dropped.length) {
            return stopBefore(
                `${dropped.join(', ')} ${dropped.length > 1 ? 'have values' : 'has a value'} but no step of the program types ` +
                    `${dropped.length > 1 ? 'them' : 'it'} (Run 1 left ${dropped.length > 1 ? 'them' : 'it'} blank or never typed ` +
                    `${dropped.length > 1 ? 'them' : 'it'}), so the replay would drop ${dropped.length > 1 ? 'them' : 'it'}`,
                'param_dropped',
            )
        }
        const fixed = program.steps.find((s) => s.op === 'fill' && !s.param && normalizeText(s.value ?? '') !== '')
        if (fixed) return stopBefore(`the program types a fixed value into ${fixed.target}, which would repeat Run 1's value`, 'fixed_value')
        const unsafe = this.unsafeStep(program.steps, program.commit_target)
        if (unsafe !== null) return stopBefore(unsafe, 'step_not_replayable')
        if (!this.requireReopen && program.steps.some((s) => s.repaired === true)) {
            // A repaired selector is a guess that only the reopened record, read by parameter, can confirm.
            return stopBefore('the program has a repaired field, which only the reopened record can confirm, and requireReopen is false', 'repair_unverifiable')
        }
        let itemKey: string
        try {
            itemKey = canonicalItemKey(...(program.item_key_fields.map((k) => params[k]) as (string | null | undefined)[]))
        } catch (err) {
            return stopBefore((err as Error).message, 'bad_key')
        }
        const reopen = driver.reopenText
        // One decision for both: stop without a reopen, and read the reopened record when one is needed.
        const useReopen = this.requireReopen || program.check_reopened
        if (useReopen && !reopen) return this.cannotReopen('warm', itemKey, params, program)
        const got = await this.claimOrStop('warm', itemKey, params, program)
        if (!('claim' in got)) return got
        const { lease, claim } = got

        const expected: ExpectedField[] = []
        const written = new Set<string>()
        const repaired: { stepIndex: number; from: string; to: string }[] = []
        const doStep = async (step: ProgramStep, target: string): Promise<void> => {
            if (step.op === 'goto') {
                if (!driver.goto) throw new TypeError(`this driver can't open ${target}`)
                await driver.goto(target)
            } else if (step.op === 'fill') {
                await driver.fill(target, step.param ? String(params[step.param]) : (step.value ?? ''))
            } else {
                // unsafeStep let only safeClickTargets through.
                await driver.click(target)
            }
        }
        const stopBeforeSave = async (reason: string, code: string): Promise<AutoRunResult> => {
            await this.quietly(() => lease.release(claim, { note: LEASE_NOTES.driftStopped }))
            return this.result('STOPPED', 'warm', { itemKey, reason: `${reason}; nothing was saved`, code, params, program, repaired })
        }
        const alive = keepAlive(lease, claim)
        try {
            for (const [index, step] of program.steps.entries()) {
                let target = step.target
                try {
                    try {
                        await doStep(step, target)
                    } catch (err) {
                        if (repaired.length && step.op === 'fill' && this.options.onDriftRepair) {
                            // Two repaired fields could trade places, and both checks would agree with the
                            // swap. Only one repair per run, so the others go through their own selectors.
                            return await stopBeforeSave(
                                `step ${index} (${step.op} ${step.target}) failed after step ${repaired[0]?.stepIndex} ` +
                                    'was already repaired; one run repairs at most one field',
                                'ambiguous_repair',
                            )
                        }
                        if (!(this.requireReopen && useReopen && reopen) && step.op === 'fill' && this.options.onDriftRepair) {
                            // The post-save screen shows a value wherever it landed, so it can't tell a repair
                            // that filled the right field from one that filled another.
                            return await stopBeforeSave(
                                `step ${index} (${step.op} ${step.target}) failed, and a repaired field can only be ` +
                                    'checked in the reopened record (requireReopen is false)',
                                'repair_unverifiable',
                            )
                        }
                        const fixedTarget = await this.repairTarget(driver, params, program, index, step, err)
                        if (fixedTarget === null) throw err
                        await doStep(step, fixedTarget)
                        repaired.push({ stepIndex: index, from: step.target, to: fixedTarget })
                        target = fixedTarget
                    }
                } catch (err) {
                    return await stopBeforeSave(`step ${index} (${step.op} ${step.target}) failed: ${errorText(err)}`, 'step_failed')
                }
                if (step.op === 'fill') {
                    // Every filled field, an emptied one included, is checked in the reopened record. Two
                    // steps that wrote one selector would leave one value for two fields, so that stops
                    // before the save.
                    if (written.has(target)) {
                        return await stopBeforeSave(`step ${index} wrote ${target}, which an earlier step already wrote`, 'conflicting_targets')
                    }
                    written.add(target)
                    // Checked under the parameter it binds, or the program's selector: never under a
                    // selector a repair chose, in this run or an earlier one, which would make the check
                    // agree with the guess.
                    expected.push({
                        name: step.target,
                        value: step.param ? String(params[step.param]) : (step.value ?? ''),
                        keys: fieldKeys(step.param, step.target, step.repaired === true || target !== step.target),
                    })
                }
            }
        } finally {
            await alive.stop()
        }

        const check = new ScreenCheck(
            expected,
            program.error_markers,
            useReopen && reopen ? async () => reopen.call(driver, { ...params }) : null,
        )
        const settled = await this.settle(
            async () => driver.click(program.commit_target),
            () => check.read(async () => driver.screenText()),
            lease,
            claim,
        )
        if (!this.confirmed(settled, check)) {
            // A repaired selector that didn't lead to a checked save is never kept.
            return this.unconfirmed(settled, check, 'warm', itemKey, params, 0, lease, claim, program, repaired)
        }
        let saved = program
        let note = ''
        let code = 'verified_replayed'
        if (repaired.length) {
            const steps = program.steps.map((s, i) => {
                const to = repaired.find((r) => r.stepIndex === i)?.to
                return to === undefined ? { ...s } : { ...s, target: to, repaired: true }
            })
            // Every later replay reads the reopened record too: the screen can't confirm a repaired field.
            const body = programBody({ ...program, steps, check_reopened: true })
            saved = { ...body, sha256: sha256Hex(canonicalJson(body)) }
            const which = repaired.map((r) => `step ${r.stepIndex}`).join(', ')
            try {
                await this.saveProgram(saved)
                note = `; repaired ${which} and saved the program`
                code = 'verified_repaired'
            } catch (err) {
                // The record is saved and the lease committed: report that; the old program stays cached.
                note = `; repaired ${which}, but the program could not be cached: ${errorText(err)}`
                code = 'verified_repair_cache_failed'
            }
        }
        return this.result('VERIFIED', 'warm', {
            itemKey,
            reason: `replayed with no agent; ${check.reason}${note}`,
            code,
            params,
            settle: settled,
            checkedHow: check.checkedHow,
            program: saved,
            programPath: this.programPath,
            repaired,
        })
    }

    /**
     * Ask `onDriftRepair` for a new selector. It sees the page with every
     * parameter value and typed value masked, every id, class and name the
     * declared targets don't name for that attribute masked, the failing
     * selector masked the same way, the parameter as a generated slot (`param_<n>`, n counting
     * the program's sorted parameter names) unless `repairParamNames` lists
     * it, and a fixed error code instead of the driver's message. Any failure
     * here, including a page the masker can't parse, means no repair.
     */
    private async repairTarget(
        driver: Driver,
        params: Params,
        program: CompiledProgram,
        index: number,
        step: ProgramStep,
        err: unknown,
    ): Promise<string | null> {
        const hook = this.options.onDriftRepair
        // Only fills: a repaired click could land on the save control and save outside the lease. Only
        // fills with a parameter: the reopened record confirms a repaired field under its parameter.
        if (!hook || !driver.html || step.op !== 'fill' || step.param === null) return null
        try {
            const html = await driver.html()
            if (typeof html !== 'string') return null
            const values = [...Object.values(params).map(String), ...program.steps.map((s) => s.value ?? '')]
            // Only ids, classes and names that selectors in the caller's code declare stay readable.
            const declared = [
                ...(this.options.reusableTargets ?? []),
                ...(this.options.commitTargets ?? []),
                ...(this.options.safeClickTargets ?? []),
            ]
            const masked = maskHtmlForRepair(html, values, { staticLabels: this.options.repairLabels ?? [], staticSelectors: declared })
            let param: string | null = null
            if (step.param !== null) {
                // A runtime parameter name can itself be a record code, so it goes as a slot unless declared.
                const words = new Set(values.flatMap((v) => normalizeText(v).match(/[\p{L}\p{M}\p{N}]+/gu) ?? []))
                const leaks = (normalizeText(step.param).match(/[\p{L}\p{M}\p{N}]+/gu) ?? []).some((w) => words.has(w))
                const trusted = (this.options.repairParamNames?.includes(step.param) ?? false) && !leaks
                param = trusted ? step.param : `param_${[...program.params].sort().indexOf(step.param) + 1}`
            }
            const answer = await hook({
                workflowId: this.workflowId,
                app: this.app,
                stepIndex: index,
                op: step.op,
                target: masked.mask(step.target),
                param,
                error: (err as Error)?.name === 'TimeoutError' ? 'selector_not_found' : 'step_failed',
                maskedHtml: masked.html,
            })
            if (typeof answer !== 'string' || !answer.trim()) return null
            const fixed = masked.unmask(answer.trim())
            // Never the save control, never a field another step writes (one value would overwrite
            // the other), and only a control declared the same for every record.
            if (fixed === program.commit_target || program.steps.some((s) => s.target === fixed)) return null
            if (!this.isReusableTarget(fixed)) return null
            return fixed
        } catch {
            return null
        }
    }

    // -- outcomes ---------------------------------------------------------------
    /** A lease call whose answer changes nothing about the result: an error is ignored. */
    private async quietly(call: () => Promise<unknown>): Promise<void> {
        try {
            await call()
        } catch {
            // The row keeps its last state: held, and uncertain once a save was reserved.
        }
    }

    private confirmed(settled: SettleResult, check: ScreenCheck): boolean {
        return settled.outcome === 'COMMITTED' && settled.leaseCommitted && check.passed
    }

    private async unconfirmed(
        settled: SettleResult,
        check: ScreenCheck,
        mode: 'cold' | 'warm',
        itemKey: string,
        params: Params,
        agentCalls: number,
        lease: WorkLease,
        claim: LeaseClaim,
        program?: CompiledProgram,
        repaired?: { stepIndex: number; from: string; to: string }[],
    ): Promise<AutoRunResult> {
        // A screen can only refute a save whose click went through. When the
        // click itself failed (the control moved or vanished), the run can't
        // tell whether anything was saved, so the receipt says uncertain.
        const refuted = check.refuted && settled.submitStatus === 'ACKED'
        // Only a note on a row settleOnce already left uncertain: its failure must not cost the receipt.
        if (refuted) await this.quietly(() => lease.markUncertain(claim, LEASE_NOTES.readbackRefuted))
        return this.result('STOPPED', mode, {
            itemKey,
            reason: `save ${settled.outcome}: ${settled.reason}; post-save check: ${check.reason}`,
            code: `save_${settled.outcome.toLowerCase()}`,
            params,
            agentCalls,
            settle: settled,
            refuted,
            checkedHow: refuted ? check.checkedHow : 'unchecked',
            program,
            repaired,
        })
    }

    private result(outcome: AutoRunOutcome, mode: 'cold' | 'warm', f: ResultFields): AutoRunResult {
        const submits = f.settle?.submits ?? 0
        // Whether the save may have gone out, not how many times the callback ran or how settling ended.
        const dispatched = f.settle?.dispatched ?? false
        let receiptOutcome: ReceiptOutcome
        let checkedHow: CheckedHow = f.checkedHow ?? 'unchecked'
        if (outcome === 'VERIFIED') receiptOutcome = 'confirmed'
        else if (dispatched && f.refuted) receiptOutcome = 'refuted'
        else if (dispatched) receiptOutcome = 'uncertain'
        else {
            receiptOutcome = 'blocked'
            checkedHow = 'unchecked'
        }
        const programSha = f.program?.sha256 ?? null
        const key = this.signingKey
        if (key === undefined && !warnedUnsigned) {
            warnedUnsigned = true
            process.emitWarning(
                'autoCompile receipts are not signed: pass signingKey (an Ed25519 private key) to sign them. ' +
                    'Unsigned receipts carry a SHA-256 digest only, which shows a receipt is intact but not who wrote it.',
                { code: 'OPENADAPT_UNSIGNED_RECEIPT' },
            )
        }
        const receipt = buildReceipt(
            {
                outcome: receiptOutcome,
                checkedHow,
                action: `auto_compile:${this.workflowId}`,
                requestKey: sha256Hex(canonicalJson({ app: this.app, item_key: f.itemKey })),
                argumentsSha256: sha256Hex(canonicalJson(f.params)),
                dispatched,
                identity: {
                    workflow_id: this.workflowId,
                    app: this.app,
                    // A digest, never the key itself: the key is a record's name or number.
                    item_key_sha256: f.itemKey ? sha256Hex(f.itemKey) : null,
                    mode,
                    result: outcome,
                    agent_calls: f.agentCalls ?? 0,
                    submits,
                    program_sha256: programSha,
                },
                declaredBy: { workflow_id: 'caller', app: 'caller', item_key_sha256: 'auto_compile' },
                // A code, never the local reason: that may name a selector, a URL or the record.
                reason: f.code,
                contractReceiptSha256: programSha,
            },
            key,
        )
        return {
            outcome,
            verified: outcome === 'VERIFIED',
            mode,
            workflowId: this.workflowId,
            app: this.app,
            itemKey: f.itemKey,
            agentCalls: f.agentCalls ?? 0,
            submits,
            reason: f.reason,
            reasonCode: f.code,
            receipt,
            compiled: f.compiled ?? false,
            programPath: f.programPath ?? null,
            programSha256: programSha,
            settle: f.settle ?? null,
            repaired: f.repaired ?? [],
        }
    }
}

/** `autoCompile(agent, { workflowId: "new-contact" }).run(driver, params)`. */
export function autoCompile(agent: Agent, options: AutoCompileOptions): AutoCompiler {
    return new AutoCompiler(agent, options)
}
