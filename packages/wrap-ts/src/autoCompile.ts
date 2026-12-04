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
 * Only `submit` is gated. List the save controls in `commitTargets` and a
 * `click` on one goes through `submit`. Any other click may still save (an
 * alternate selector for the same button, say), so before it is sent the
 * record is marked uncertain in the lease, in Run 1 and on replay. A run with
 * such a click that doesn't end in a checked save keeps the record held until
 * a person checks it. Clicks on `safeClickTargets` (a tab, a menu) are sent
 * without that hold. A `submit` on a control the agent already clicked is
 * refused. Once `submit` starts, the recording driver refuses every further
 * `goto`, `fill`, `click` and `submit`, and a second action while the save
 * is being decided cancels it. The agent must use the driver it is given; a
 * page it holds on its own is not seen.
 *
 * Only a trace that replays to the next record is compiled: every typed
 * value must come from exactly one parameter, every parameter with a value
 * must be typed somewhere, and no URL or selector may hold a parameter value
 * or a record id. On replay, a parameter with a value that no step types
 * stops the run before anything is done, so a field Run 1 left blank can't
 * be dropped silently.
 *
 * The program file has the same format and digest as the one Python's
 * `openadapt.auto_compile` writes.
 */
export const PROGRAM_SCHEMA = 'openadapt.auto_compile.program/v1'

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
    clickInFlight: 'click_in_flight',
    clickUngated: 'click_ungated',
    readbackRefuted: 'readback_refuted',
    driftStopped: 'drift_stopped',
} as const

export type AutoRunOutcome = 'VERIFIED' | 'STOPPED' | 'DUPLICATE_SKIPPED'
export type Params = Record<string, string | number | boolean>

type MaybePromise<T> = T | Promise<T>

/**
 * What `reopenText` returns: the reopened page's text; or the record's fields
 * keyed by the selectors the run filled (the strongest form: each value is
 * compared with its own field); or null when the record isn't there.
 */
export type Reopened = string | Record<string, string | number> | null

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
    /** Open the saved record again (a list search, a detail page) and return its text, its fields, or null. */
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
 * return its text) so the post-save check also reads the reopened record;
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
     * Selectors of controls that never save (a tab, a dropdown). Clicks on
     * them are sent without first marking the record uncertain. Every other
     * click is treated as one that may save.
     */
    safeClickTargets?: readonly string[]
    /**
     * Default true: `VERIFIED` needs the reopened record, so a driver without
     * `reopenText` stops before anything is typed. With false, the check reads
     * only the post-save screen and the receipt says `same_screen`.
     */
    requireReopen?: boolean
    /**
     * Called in Run 2..N when a `fill` before the save fails, with a masked
     * copy of the page (no field values). Return a new selector, using the
     * placeholders from the masked page, or null. The new selector is tried
     * once; it is written to the program only when the run ends `VERIFIED`.
     * Clicks are never repaired: a new click target could be the save control.
     */
    onDriftRepair?: (request: DriftRepairRequest) => MaybePromise<string | null | undefined>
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
    reason: string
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
        steps: p.steps.map((s) => ({ op: s.op, target: s.target, value: s.value, param: s.param, check: s.check })),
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
    return { ...body, sha256: digest }
}

/**
 * The post-save check: the typed values on screen, none of the error words.
 * One read passes only when every value shows on every surface it reads.
 *
 * The reopened record needs positive evidence that it exists. Null, or a
 * page with "not found" wording, refutes the save. A page that shows only the
 * values used to look the record up (its id) proves nothing, since a "no
 * contact C-1001" page shows them too, so that read doesn't pass. When
 * `reopenText` returns the record's fields, each value must equal its own
 * field.
 */
class ScreenCheck {
    passed = false
    refuted = false
    reason = 'not run'

    constructor(
        readonly expected: Record<string, string>,
        readonly markers: readonly string[],
        readonly reopen: (() => Promise<unknown>) | null,
        /** The key-field values, normalized: the ones a lookup can echo back. */
        readonly echoes: ReadonlySet<string> = new Set(),
    ) {}

    get checkedHow(): CheckedHow {
        return this.reopen ? 'reopened' : 'same_screen'
    }

    async read(screen: () => Promise<string>): Promise<ReadBack> {
        const surfaces: [string, () => Promise<unknown>][] = [['post_save_screen', screen]]
        if (this.reopen) surfaces.push(['reopened', this.reopen])
        const names = Object.keys(this.expected)
        let held = 0
        let total = 0
        const problems: string[] = []
        let refuted = false
        for (const [surface, read] of surfaces) {
            const reopened = surface === 'reopened'
            let value: unknown
            let why = ''
            try {
                value = await read()
            } catch (err) {
                why = errorText(err)
                value = undefined
            }
            total += names.length + 1
            if (reopened && value === null) {
                refuted = true
                problems.push('reopened: the record was not found')
                continue
            }
            if (reopened && value !== undefined && typeof value === 'object' && !Array.isArray(value)) {
                const record = value as Record<string, unknown>
                for (const name of names) {
                    const got = Object.hasOwn(record, name) ? record[name] : undefined
                    const same =
                        (typeof got === 'string' || typeof got === 'number') &&
                        normalizeText(String(got)) === normalizeText(this.expected[name] as string)
                    if (same) held += 1
                    else {
                        refuted = true
                        problems.push(`reopened:${name} holds a different value`)
                    }
                }
                held += 1 // a record came back, so it exists
                continue
            }
            if (typeof value !== 'string') {
                problems.push(`${surface}: unreadable (${why || `read returned ${value === undefined ? 'nothing' : typeof value}`})`)
                continue
            }
            const text = value
            let fresh = 0
            for (const name of names) {
                const want = this.expected[name] as string
                if (shows(want, text)) {
                    held += 1
                    if (!this.echoes.has(normalizeText(want))) fresh += 1
                } else {
                    refuted = true
                    problems.push(`${surface}:${name} not shown`)
                }
            }
            const found = markersIn(text, reopened ? [...this.markers, ...NOT_FOUND_MARKERS] : this.markers)
            if (found.length) {
                refuted = true
                problems.push(`${surface}: error text ${found.join(', ')}`)
            } else held += 1
            if (reopened && names.length > 0 && fresh === 0) {
                total += 1
                problems.push('reopened: only the values used to look the record up show, and a "not found" page can show those too')
            }
        }
        if (names.length === 0) {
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

let warnedUnsigned = false

// ---------------------------------------------------------------------------
// the compiler
// ---------------------------------------------------------------------------

interface ResultFields {
    itemKey: string
    reason: string
    params: Params
    agentCalls?: number
    settle?: SettleResult | null
    checkedHow?: CheckedHow
    refuted?: boolean
    compiled?: boolean
    program?: CompiledProgram | null
    programPath?: string | null
    /** A click outside `submit` may have saved: the receipt says uncertain, not blocked. */
    maybeSent?: boolean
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

    /** Run 2..N when a program is cached for this workflow, else Run 1. */
    async run(driver: Driver, params: Params): Promise<AutoRunResult> {
        params = { ...params }
        let program: CompiledProgram | null
        try {
            program = await this.loadProgram()
        } catch (err) {
            return this.result('STOPPED', 'warm', {
                itemKey: '',
                reason: `cached program can't be used: ${errorText(err)}`,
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
            params,
            program,
        })
    }

    private isSafeClick(target: string): boolean {
        return this.options.safeClickTargets?.includes(target) ?? false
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
        const stop = (reason: string, outcome: AutoRunOutcome = 'STOPPED') =>
            this.result(outcome, mode, { itemKey, reason, params, program })
        if (!itemKey) return stop('every key field is empty, so the record has no key; nothing was done')
        let lease: WorkLease
        let claimed: LeaseClaim
        try {
            lease = this.newLease()
            claimed = await this.claim(lease, itemKey)
        } catch (err) {
            if (err instanceof LeaseConfigError) return stop(`the work lease is not set up: ${err.message}`)
            if (err instanceof LeaseUnavailable || (err as NodeJS.ErrnoException)?.code) {
                return stop(`the work lease could not be reached (${(err as Error).message}); nothing was done`)
            }
            throw err
        }
        if (isGranted(claimed)) return { lease, claim: claimed }
        if (claimed.decision === 'SKIP_COMMITTED') return stop('this record was already saved; nothing was done', 'DUPLICATE_SKIPPED')
        return stop(`record is held by ${claimed.record?.holder ?? '?'} (${claimed.decision}); nothing was done`)
    }

    /** Mark the claim uncertain before a click that may save. False: the hold wasn't taken, so don't click. */
    private async holdForClick(lease: WorkLease, claim: LeaseClaim): Promise<boolean> {
        try {
            return (await lease.heartbeat(claim)) && (await lease.markUncertain(claim, LEASE_NOTES.clickInFlight))
        } catch {
            return false
        }
    }

    private settleOptions(): SettleOptions {
        return { initialDelayMs: 500, maxPolls: 4, budgetMs: 15_000, ...this.options.settle }
    }

    // -- Run 1 ----------------------------------------------------------------
    private async cold(driver: Driver, params: Params): Promise<AutoRunResult> {
        let fields: string[]
        try {
            fields = keyFields(params, this.options.key)
        } catch (err) {
            return this.result('STOPPED', 'cold', { itemKey: '', reason: (err as Error).message, params })
        }
        const itemKey = canonicalItemKey(...fields.map((k) => params[k]))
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
        // A click outside `submit` that may have saved the record.
        let ungated: string | null = null
        let clickedOutsideGate = false
        let heldForClick = false
        // Set synchronously when submit starts, so two saves can't both pass the guard.
        let sealed = false
        // An action tried while the save was being decided: the save is cancelled.
        let interfered = false
        let inflight = 0
        const closed = () => {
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
                ungated = target
                throw new CommitRejected(`${target} was already clicked outside submit; the save may have been sent ungated`)
            }
            // The card and the check are frozen here: nothing can change the staged steps from now on.
            const frozen = steps.map((s) => ({ ...s }))
            const staged: Record<string, string> = {}
            for (const s of frozen) if (s.op === 'fill') staged[s.target] = s.value ?? ''
            const card: StagedCard = {
                workflowId: this.workflowId,
                app: this.app,
                itemKey,
                commitTarget: target,
                fields: { ...staged },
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
            if (interfered) {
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
            if (interfered) {
                rejected = true
                throw new CommitRejected('the agent acted while the save was being decided; the save was not sent')
            }
            const already = new Set(markersIn(before, markersAll))
            const expected: Record<string, string> = {}
            for (const [k, v] of Object.entries(staged)) if (normalizeText(v)) expected[k] = v
            const reopen = driver.reopenText
            check = new ScreenCheck(
                expected,
                markersAll.filter((m) => !already.has(m)),
                reopen ? async () => reopen.call(driver, { ...params }) : null,
                new Set(fields.map((k) => normalizeText(String(params[k])))),
            )
            commitTarget = target
            const screenCheck = check
            settled = await settleOnce({
                submit: async () => driver.click(target),
                readBack: () => screenCheck.read(async () => driver.screenText()),
                lease,
                claim,
                options: this.settleOptions(),
            })
        }

        const recorder: RecordingDriver = {
            goto: async (url) => {
                closed()
                if (!driver.goto) throw new TypeError('this driver has no goto')
                return track(async () => {
                    const out = await (driver.goto as (u: string) => MaybePromise<unknown>)(url)
                    steps.push({ op: 'goto', target: String(url), value: null, param: null, check: false })
                    return out
                })
            },
            fill: async (target, value) => {
                closed()
                return track(async () => {
                    const out = await driver.fill(target, String(value))
                    steps.push({ op: 'fill', target: String(target), value: String(value), param: null, check: false })
                    return out
                })
            },
            click: async (target) => {
                const t = String(target)
                if (commitTargets?.includes(t)) return submit(t)
                closed()
                return track(async () => {
                    if (!this.isSafeClick(t)) {
                        // This click may save (another selector for the same button). Hold the record first, so a
                        // crash or a refused card after it can't free the record for a second save.
                        if (!heldForClick && !(await this.holdForClick(lease, claim))) {
                            rejected = true
                            throw new CommitRejected(`the lease could not hold the record before clicking ${t}; the click was not sent`)
                        }
                        heldForClick = true
                        clickedOutsideGate = true
                    }
                    const out = await driver.click(t)
                    steps.push({ op: 'click', target: t, value: null, param: null, check: false })
                    return out
                })
            },
            screenText: async () => driver.screenText(),
            submit,
        }

        const calls = { n: 0 }
        let agentError: unknown = null
        const alive = keepAlive(lease, claim)
        try {
            await this.driveAgent(recorder, params, calls)
        } catch (err) {
            agentError = err
        } finally {
            await alive.stop()
        }

        // TypeScript can't see the assignments inside `submit`.
        const done = settled as SettleResult | null
        const screen = check as ScreenCheck | null
        if (done === null || screen === null) {
            const maybeSaved = ungated as string | null
            if (maybeSaved !== null || clickedOutsideGate) {
                // A click may have saved with no gate and no lease commit.
                // Freeing the record would let a retry save it again.
                const why =
                    maybeSaved !== null
                        ? `${maybeSaved} was clicked before submit, so the save may have been sent outside the gate`
                        : 'the agent clicked outside submit and never saved through it, so a click may have saved the record (list controls that never save in safeClickTargets to rule that out)'
                await lease.markUncertain(claim, LEASE_NOTES.clickUngated)
                return this.result('STOPPED', 'cold', {
                    itemKey,
                    reason: `${why}; the record stays held until a person checks it`,
                    params,
                    agentCalls: calls.n,
                    maybeSent: true,
                })
            }
            await lease.release(claim, { note: rejected ? LEASE_NOTES.refused : LEASE_NOTES.run1NoSave })
            let reason: string
            if (rejected) reason = 'the save was refused before it was sent'
            else if (agentError !== null) reason = `agent stopped before a save: ${errorText(agentError)}`
            else reason = 'agent finished without a save'
            if (agentError instanceof CommitRejected) reason += ` (${agentError.message})`
            return this.result('STOPPED', 'cold', { itemKey, reason, params, agentCalls: calls.n })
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
                params,
                agentCalls: calls.n,
                settle: done,
                checkedHow: screen.checkedHow,
            })
        }
        const compiled = this.compile(steps, commitTarget, params, fields, screen)
        const path = typeof compiled === 'string' ? null : await this.saveProgram(compiled)
        return this.result('VERIFIED', 'cold', {
            itemKey,
            reason: `saved and checked (${screen.reason}); ` + (typeof compiled === 'string' ? `not compiled: ${compiled}` : 'compiled'),
            params,
            agentCalls: calls.n,
            settle: done,
            checkedHow: screen.checkedHow,
            compiled: typeof compiled !== 'string',
            program: typeof compiled === 'string' ? null : compiled,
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
     * The program for a verified Run 1, or why it can't be one. A program must
     * replay to the next record, so a trace is not compiled when Run 2 would
     * repeat anything of Run 1's record: a typed value no single parameter
     * explains (a formatted or combined value, or one the agent made up), a
     * parameter with a value that no step types, or a URL or selector that
     * holds a parameter value or a record id.
     */
    private compile(
        steps: ProgramStep[],
        commitTarget: string,
        params: Params,
        keyNames: string[],
        check: ScreenCheck,
    ): CompiledProgram | string {
        if (steps.some((s) => s.op === 'click' && s.target === commitTarget)) {
            return `the trace clicks the save control ${commitTarget} before the save`
        }
        const valued = Object.keys(params)
            .filter((k) => normalizeText(String(params[k])) !== '')
            .sort()
        const holdsValue = (text: string): string | undefined => valued.find((k) => shows(String(params[k]), text))
        for (const target of [...steps.map((s) => s.target), commitTarget]) {
            const k = holdsValue(target)
            if (k !== undefined) return `the selector or URL ${JSON.stringify(target)} holds the value of ${k}, so a replay would act on Run 1's record`
        }
        for (const step of steps) {
            const ids = step.op === 'goto' ? recordLikeTokens(step.target) : []
            if (ids.length) return `the URL ${JSON.stringify(step.target)} looks like it names one record, so a replay would open Run 1's record`
        }
        const out: ProgramStep[] = []
        const bound = new Set<string>()
        for (const step of steps) {
            if (step.op !== 'fill') {
                out.push({ ...step })
                continue
            }
            const value = step.value ?? ''
            if (normalizeText(value) === '') {
                // An empty fill clears the field; it says nothing about which parameter it was, so it binds none.
                out.push({ op: 'fill', target: step.target, value, param: null, check: false })
                continue
            }
            const sources = Object.keys(params).filter((k) => String(params[k]) === value)
            if (sources.length > 1) {
                return `the value typed into ${step.target} matches several parameters (${sources.sort().join(', ')})`
            }
            const source = sources[0]
            if (source === undefined) {
                return `the value typed into ${step.target} is not one parameter's value, so a replay would type Run 1's value; pass it as a parameter`
            }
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

    // -- Run 2..N ---------------------------------------------------------------
    private async warm(driver: Driver, params: Params, program: CompiledProgram): Promise<AutoRunResult> {
        const stopBefore = (reason: string, itemKey = '') =>
            this.result('STOPPED', 'warm', { itemKey, reason: `${reason}; nothing was done`, params, program })
        const given = Object.keys(params).sort()
        if (given.join('\n') !== [...program.params].sort().join('\n')) {
            return stopBefore(`params ${JSON.stringify(given)} don't match the program's ${JSON.stringify(program.params)}`)
        }
        // A parameter with a value that no step types would be dropped without a word.
        const typed = new Set(program.steps.filter((s) => s.op === 'fill' && s.param).map((s) => s.param as string))
        const dropped = given.filter((k) => !typed.has(k) && normalizeText(String(params[k])) !== '')
        if (dropped.length) {
            return stopBefore(
                `${dropped.join(', ')} ${dropped.length > 1 ? 'have values' : 'has a value'} but no step of the program types ` +
                    `${dropped.length > 1 ? 'them' : 'it'} (Run 1 left ${dropped.length > 1 ? 'them' : 'it'} blank or never typed ` +
                    `${dropped.length > 1 ? 'them' : 'it'}), so the replay would drop ${dropped.length > 1 ? 'them' : 'it'}`,
            )
        }
        const fixed = program.steps.find((s) => s.op === 'fill' && !s.param && normalizeText(s.value ?? '') !== '')
        if (fixed) return stopBefore(`the program types a fixed value into ${fixed.target}, which would repeat Run 1's value`)
        const itemKey = canonicalItemKey(...program.item_key_fields.map((k) => params[k]))
        const reopen = driver.reopenText
        // One decision for both: stop without a reopen, and read the reopened record when one is needed.
        const useReopen = this.requireReopen || program.check_reopened
        if (useReopen && !reopen) return this.cannotReopen('warm', itemKey, params, program)
        const got = await this.claimOrStop('warm', itemKey, params, program)
        if (!('claim' in got)) return got
        const { lease, claim } = got

        const expected: Record<string, string> = {}
        const repaired: { stepIndex: number; from: string; to: string }[] = []
        let clicked = false
        const doStep = async (step: ProgramStep, target: string): Promise<void> => {
            if (step.op === 'goto') {
                if (!driver.goto) throw new TypeError(`this driver can't open ${target}`)
                await driver.goto(target)
            } else if (step.op === 'fill') {
                await driver.fill(target, step.param ? String(params[step.param]) : (step.value ?? ''))
            } else {
                if (!this.isSafeClick(target) && !clicked) {
                    // A click may save: hold the record before it, as Run 1 did.
                    if (!(await this.holdForClick(lease, claim))) throw new Error(`the lease could not hold the record before clicking ${target}`)
                    clicked = true
                }
                await driver.click(target)
            }
        }
        const alive = keepAlive(lease, claim)
        try {
            for (const [index, step] of program.steps.entries()) {
                try {
                    try {
                        await doStep(step, step.target)
                    } catch (err) {
                        const fixedTarget = await this.repairTarget(driver, params, program, index, step, err)
                        if (fixedTarget === null) throw err
                        await doStep(step, fixedTarget)
                        repaired.push({ stepIndex: index, from: step.target, to: fixedTarget })
                    }
                } catch (err) {
                    const reason = `step ${index} (${step.op} ${step.target}) failed: ${errorText(err)}`
                    if (clicked) {
                        // An earlier click may have saved: keep the record held.
                        await lease.markUncertain(claim, LEASE_NOTES.clickUngated)
                        return this.result('STOPPED', 'warm', {
                            itemKey,
                            reason: `${reason}; a click before it may have saved, so the record stays held until a person checks it`,
                            params,
                            program,
                            maybeSent: true,
                        })
                    }
                    await lease.release(claim, { note: LEASE_NOTES.driftStopped })
                    return this.result('STOPPED', 'warm', { itemKey, reason: `${reason}; nothing was saved`, params, program })
                }
                if (step.op === 'fill' && step.check) {
                    const value = step.param ? String(params[step.param]) : (step.value ?? '')
                    // Keyed by the compiled target, so a repair can't merge two fields' checks into one.
                    if (normalizeText(value)) expected[step.target] = value
                }
            }
        } finally {
            await alive.stop()
        }

        const check = new ScreenCheck(
            expected,
            program.error_markers,
            useReopen && reopen ? async () => reopen.call(driver, { ...params }) : null,
            new Set(program.item_key_fields.map((k) => normalizeText(String(params[k])))),
        )
        const settled = await settleOnce({
            submit: async () => driver.click(program.commit_target),
            readBack: () => check.read(async () => driver.screenText()),
            lease,
            claim,
            options: this.settleOptions(),
        })
        if (!this.confirmed(settled, check)) {
            // A repaired selector that didn't lead to a checked save is never kept.
            return this.unconfirmed(settled, check, 'warm', itemKey, params, 0, lease, claim, program, repaired)
        }
        let saved = program
        let note = ''
        if (repaired.length) {
            const steps = program.steps.map((s, i) => ({ ...s, target: repaired.find((r) => r.stepIndex === i)?.to ?? s.target }))
            const body = programBody({ ...program, steps })
            saved = { ...body, sha256: sha256Hex(canonicalJson(body)) }
            await this.saveProgram(saved)
            note = `; repaired ${repaired.map((r) => `step ${r.stepIndex}`).join(', ')} and saved the program`
        }
        return this.result('VERIFIED', 'warm', {
            itemKey,
            reason: `replayed with no agent; ${check.reason}${note}`,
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
     * parameter value and typed value masked, and the failing selector and
     * error masked the same way. Any failure here, including a page the
     * masker can't parse, means no repair.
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
        // Only fills: a repaired click could land on the save control and save outside the lease.
        if (!hook || !driver.html || step.op !== 'fill') return null
        try {
            const html = await driver.html()
            if (typeof html !== 'string') return null
            const values = [...Object.values(params).map(String), ...program.steps.map((s) => s.value ?? '')]
            const masked = maskHtmlForRepair(html, values)
            const answer = await hook({
                workflowId: this.workflowId,
                app: this.app,
                stepIndex: index,
                op: step.op,
                target: masked.mask(step.target),
                param: step.param,
                error: masked.mask(errorText(err)),
                maskedHtml: masked.html,
            })
            if (typeof answer !== 'string' || !answer.trim()) return null
            const fixed = masked.unmask(answer.trim())
            // Never the save control, and never a field another step writes: one value would overwrite the other.
            if (fixed === program.commit_target || program.steps.some((s) => s.target === fixed)) return null
            return fixed
        } catch {
            return null
        }
    }

    // -- outcomes ---------------------------------------------------------------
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
        if (refuted) await lease.markUncertain(claim, LEASE_NOTES.readbackRefuted)
        return this.result('STOPPED', mode, {
            itemKey,
            reason: `save ${settled.outcome}: ${settled.reason}; post-save check: ${check.reason}`,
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
        let receiptOutcome: ReceiptOutcome
        let checkedHow: CheckedHow = f.checkedHow ?? 'unchecked'
        if (outcome === 'VERIFIED') receiptOutcome = 'confirmed'
        else if (submits && f.refuted) receiptOutcome = 'refuted'
        else if (submits || f.maybeSent) receiptOutcome = 'uncertain'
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
                dispatched: submits > 0 || Boolean(f.maybeSent),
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
                reason: f.reason,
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
