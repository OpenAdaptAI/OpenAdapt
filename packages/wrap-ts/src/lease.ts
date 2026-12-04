import { randomUUID } from 'node:crypto'
import { mkdir, open, readFile, rename, rm, stat } from 'node:fs/promises'
import { hostname } from 'node:os'
import { join } from 'node:path'

import { sha256Hex } from './canonical.js'

/**
 * A work lease makes sure one record is saved once, however many workers or
 * retries reach it. A worker claims `(app, itemKey)` before touching the form,
 * marks the claim uncertain before it clicks Save, and commits it once the
 * save shows on screen. The rules are the ones Python's
 * `openadapt.transducer_concurrency.SharedWorkLease` applies:
 *
 * - a committed item is never claimed again (`SKIP_COMMITTED`);
 * - a live claim makes everyone else wait (`WAIT`);
 * - an expired claim may be taken over, and the fence number goes up, so the
 *   old holder's later calls are refused (`TAKEOVER`);
 * - a claim marked uncertain (a save was sent and its result is unknown) is
 *   never taken over, even after it expires, until its holder commits it or a
 *   person settles it with `resolve` (`HELD_UNCERTAIN`).
 */
export type LeaseState = 'PENDING' | 'COMMITTED' | 'RELEASED'

export type ClaimDecision = 'GRANTED' | 'TAKEOVER' | 'WAIT' | 'SKIP_COMMITTED' | 'HELD_UNCERTAIN'

/** One item's row. Times are epoch milliseconds. */
export interface LeaseRecord {
    app: string
    itemKey: string
    holder: string
    fence: number
    state: LeaseState
    uncertain: boolean
    claimedAt: number
    expiresAt: number
    committedAt: number | null
    note: string
}

/** The answer to one claim. `record` is the row that blocked it when not granted. */
export interface LeaseClaim {
    app: string
    itemKey: string
    holder: string
    decision: ClaimDecision
    fence: number
    expiresAt: number
    previousHolder: string
    record: LeaseRecord | null
}

export function isGranted(claim: LeaseClaim): boolean {
    return claim.decision === 'GRANTED' || claim.decision === 'TAKEOVER'
}

export interface ReleaseOptions {
    note?: string
    /** Release even though a save is marked uncertain. Only when you know nothing was saved. */
    evenIfUncertain?: boolean
}

export interface WorkLease {
    readonly workerId: string
    readonly ttlMs: number
    claim(app: string, itemKey: string, options?: { ttlMs?: number }): Promise<LeaseClaim>
    heartbeat(claim: LeaseClaim, options?: { ttlMs?: number }): Promise<boolean>
    commit(claim: LeaseClaim, note?: string): Promise<boolean>
    release(claim: LeaseClaim, options?: ReleaseOptions): Promise<boolean>
    markUncertain(claim: LeaseClaim, note?: string): Promise<boolean>
    status(app: string, itemKey: string): Promise<LeaseRecord | null>
}

/** The lease could not be reached, or gave an answer that isn't one. A claim never reads this as free. */
export class LeaseUnavailable extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'LeaseUnavailable'
    }
}

export function newWorkerId(): string {
    return `${process.pid}-${randomUUID().replaceAll('-', '').slice(0, 12)}`
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

// ---------------------------------------------------------------------------
// The rules, as pure functions over one row
// ---------------------------------------------------------------------------

/** Decide a claim on `rec` and return the answer and the row to store (null: leave it). */
export function decideClaim(
    rec: LeaseRecord | null,
    app: string,
    itemKey: string,
    holder: string,
    now: number,
    ttlMs: number,
): { claim: LeaseClaim; next: LeaseRecord | null } {
    const refused = (decision: ClaimDecision): { claim: LeaseClaim; next: null } => ({
        claim: { app, itemKey, holder, decision, fence: 0, expiresAt: 0, previousHolder: '', record: rec },
        next: null,
    })
    if (rec?.state === 'COMMITTED') return refused('SKIP_COMMITTED')
    if (rec?.state === 'PENDING') {
        if (rec.uncertain) return refused('HELD_UNCERTAIN')
        if (rec.expiresAt > now) return refused('WAIT')
    }
    const fence = (rec?.fence ?? 0) + 1
    const expiresAt = now + ttlMs
    const next: LeaseRecord = {
        app,
        itemKey,
        holder,
        fence,
        state: 'PENDING',
        uncertain: false,
        claimedAt: now,
        expiresAt,
        committedAt: null,
        note: '',
    }
    const decision: ClaimDecision = rec?.state === 'PENDING' ? 'TAKEOVER' : 'GRANTED'
    return {
        claim: { app, itemKey, holder, decision, fence, expiresAt, previousHolder: rec?.holder ?? '', record: null },
        next,
    }
}

/** True when `claim` still holds `rec`: same holder and fence, still pending. */
export function holds(rec: LeaseRecord | null, claim: { holder: string; fence: number }): rec is LeaseRecord {
    return rec !== null && rec.state === 'PENDING' && rec.holder === claim.holder && rec.fence === claim.fence
}

export type HeldVerb = 'heartbeat' | 'commit' | 'release' | 'uncertain'

/** Apply a fenced call to `rec`. Returns the new row, or null when the call is refused. */
export function applyHeld(
    rec: LeaseRecord | null,
    claim: { holder: string; fence: number },
    verb: HeldVerb,
    now: number,
    options: { ttlMs?: number; note?: string; evenIfUncertain?: boolean } = {},
): LeaseRecord | null {
    if (!holds(rec, claim)) return null
    switch (verb) {
        case 'heartbeat':
            return { ...rec, expiresAt: now + (options.ttlMs ?? 0) }
        case 'commit':
            return { ...rec, state: 'COMMITTED', uncertain: false, committedAt: now, note: options.note ?? '' }
        case 'release':
            if (rec.uncertain && !options.evenIfUncertain) return null
            return { ...rec, state: 'RELEASED', uncertain: false, note: options.note ?? '' }
        case 'uncertain':
            return { ...rec, uncertain: true, note: options.note ?? '' }
    }
}

/** The operator override: settle a pending item after a person checked it. Not fenced. */
export function applyResolve(
    rec: LeaseRecord | null,
    committed: boolean,
    now: number,
    note: string,
): LeaseRecord | null {
    if (rec === null || rec.state !== 'PENDING') return null
    return {
        ...rec,
        state: committed ? 'COMMITTED' : 'RELEASED',
        uncertain: false,
        committedAt: committed ? now : null,
        note,
    }
}

// ---------------------------------------------------------------------------
// Waiting and keeping a claim alive, for any lease
// ---------------------------------------------------------------------------

/**
 * Wait until the item is no longer held by a live claim, or time runs out.
 * Returns the last row seen: `COMMITTED` means skip, `RELEASED` or an expired
 * claim means it may be claimed. A claim held uncertain never ends by itself.
 */
export async function waitForItem(
    lease: WorkLease,
    app: string,
    itemKey: string,
    options: { timeoutMs: number; pollMs?: number; now?: () => number },
): Promise<LeaseRecord | null> {
    const now = options.now ?? Date.now
    const deadline = now() + Math.max(0, options.timeoutMs)
    for (;;) {
        const rec = await lease.status(app, itemKey)
        if (rec === null || rec.state !== 'PENDING' || (!rec.uncertain && rec.expiresAt <= now())) return rec
        if (now() >= deadline) return rec
        await sleep(options.pollMs ?? 250)
    }
}

export interface KeepAlive {
    /** True once a heartbeat was refused: the claim was lost. */
    readonly lost: boolean
    stop(): Promise<void>
}

/** Renew `claim` every `intervalMs` (a third of the TTL by default) until `stop()`. */
export function keepAlive(lease: WorkLease, claim: LeaseClaim, intervalMs?: number): KeepAlive {
    const every = intervalMs ?? Math.max(10, lease.ttlMs / 3)
    let lost = false
    let running: Promise<unknown> = Promise.resolve()
    const timer = setInterval(() => {
        running = running.then(async () => {
            if (lost) return
            if (!(await lease.heartbeat(claim).catch(() => false))) lost = true
        })
    }, every)
    timer.unref()
    return {
        get lost() {
            return lost
        },
        async stop() {
            clearInterval(timer)
            await running
        },
    }
}

// ---------------------------------------------------------------------------
// FileWorkLease: one machine, any number of processes
// ---------------------------------------------------------------------------

export interface FileWorkLeaseOptions {
    workerId?: string
    ttlMs?: number
    /** A lock directory older than this is taken as left behind by a crashed process. */
    staleLockMs?: number
    /** How long one call waits for the item's lock before giving up. */
    lockTimeoutMs?: number
    /** A wall clock shared by every worker, since expiry times are compared across processes. */
    now?: () => number
}

interface LockOwner {
    pid: number
    host: string
}

/**
 * A work lease kept in a directory: one JSON file per item, named by the
 * SHA-256 of `(app, itemKey)`. Each call takes the item's lock (a directory
 * made with `mkdir`, which only one process can create), reads the row,
 * applies the rule, writes a temporary file, syncs it and renames it over the
 * row. Any number of processes on this machine may share the directory. For
 * workers on several machines, use `RemoteWorkLease`.
 */
export class FileWorkLease implements WorkLease {
    readonly dir: string
    readonly workerId: string
    readonly ttlMs: number
    private readonly staleLockMs: number
    private readonly lockTimeoutMs: number
    private readonly now: () => number

    constructor(dir: string, options: FileWorkLeaseOptions = {}) {
        if (options.ttlMs !== undefined && !(options.ttlMs > 0)) throw new RangeError('ttlMs must be positive')
        this.dir = dir
        this.workerId = options.workerId ?? newWorkerId()
        this.ttlMs = options.ttlMs ?? 60_000
        this.staleLockMs = options.staleLockMs ?? 30_000
        this.lockTimeoutMs = options.lockTimeoutMs ?? 30_000
        this.now = options.now ?? Date.now
    }

    private paths(app: string, itemKey: string): { row: string; lock: string } {
        const name = sha256Hex(`${app}\n${itemKey}`).slice(0, 40)
        return { row: join(this.dir, `${name}.json`), lock: join(this.dir, `${name}.lock`) }
    }

    private async lock(lockDir: string): Promise<void> {
        await mkdir(this.dir, { recursive: true })
        const deadline = Date.now() + this.lockTimeoutMs
        let wait = 2
        for (;;) {
            try {
                await mkdir(lockDir)
                const owner: LockOwner = { pid: process.pid, host: hostname() }
                await writeSynced(join(lockDir, 'owner'), JSON.stringify(owner))
                return
            } catch (err) {
                if ((err as NodeJS.ErrnoException).code !== 'EEXIST') throw err
            }
            if (await this.lockIsStale(lockDir)) {
                // Move it aside first, so two processes can't both remove it.
                // A lock is only stale after a crash; the window in which a
                // second breaker could move a fresh lock aside is the few
                // milliseconds between the two staleness checks.
                const aside = `${lockDir}.stale-${randomUUID()}`
                try {
                    await rename(lockDir, aside)
                    await rm(aside, { recursive: true, force: true })
                } catch {
                    // Someone else broke it first.
                }
                continue
            }
            if (Date.now() >= deadline) throw new LeaseUnavailable(`lock ${lockDir} was not free in ${this.lockTimeoutMs} ms`)
            await sleep(wait + Math.random() * wait)
            wait = Math.min(wait * 2, 50)
        }
    }

    private async lockIsStale(lockDir: string): Promise<boolean> {
        try {
            const owner = JSON.parse(await readFile(join(lockDir, 'owner'), 'utf8')) as LockOwner
            if (owner.host === hostname() && owner.pid !== process.pid) {
                try {
                    process.kill(owner.pid, 0)
                } catch (err) {
                    if ((err as NodeJS.ErrnoException).code === 'ESRCH') return true
                }
            }
        } catch {
            // No owner file yet: the holder is between mkdir and writing it.
        }
        try {
            return Date.now() - (await stat(lockDir)).mtimeMs > this.staleLockMs
        } catch {
            return false
        }
    }

    private async withRow<T>(
        app: string,
        itemKey: string,
        change: (rec: LeaseRecord | null) => { out: T; next: LeaseRecord | null },
    ): Promise<T> {
        const { row, lock } = this.paths(app, itemKey)
        await this.lock(lock)
        try {
            const rec = await readRow(row)
            const { out, next } = change(rec)
            if (next !== null) {
                const tmp = `${row}.${process.pid}.${randomUUID()}.tmp`
                await writeSynced(tmp, JSON.stringify(next))
                await rename(tmp, row)
            }
            return out
        } finally {
            await rm(lock, { recursive: true, force: true })
        }
    }

    async claim(app: string, itemKey: string, options: { ttlMs?: number } = {}): Promise<LeaseClaim> {
        const ttl = options.ttlMs ?? this.ttlMs
        return this.withRow(app, itemKey, (rec) => {
            const { claim, next } = decideClaim(rec, app, itemKey, this.workerId, this.now(), ttl)
            return { out: claim, next }
        })
    }

    private async held(
        claim: LeaseClaim,
        verb: HeldVerb,
        options: { ttlMs?: number; note?: string; evenIfUncertain?: boolean } = {},
    ): Promise<boolean> {
        if (!isGranted(claim)) return false
        try {
            return await this.withRow(claim.app, claim.itemKey, (rec) => {
                const next = applyHeld(rec, claim, verb, this.now(), options)
                return { out: next !== null, next }
            })
        } catch (err) {
            // Like RemoteWorkLease: a fenced call that can't run is a lost claim.
            if (err instanceof LeaseUnavailable) return false
            throw err
        }
    }

    heartbeat(claim: LeaseClaim, options: { ttlMs?: number } = {}): Promise<boolean> {
        return this.held(claim, 'heartbeat', { ttlMs: options.ttlMs ?? this.ttlMs })
    }

    commit(claim: LeaseClaim, note = ''): Promise<boolean> {
        return this.held(claim, 'commit', { note })
    }

    release(claim: LeaseClaim, options: ReleaseOptions = {}): Promise<boolean> {
        return this.held(claim, 'release', options)
    }

    markUncertain(claim: LeaseClaim, note = ''): Promise<boolean> {
        return this.held(claim, 'uncertain', { note })
    }

    /** Settle an item after a person checked the record, whoever holds it. */
    resolve(app: string, itemKey: string, committed: boolean, note = ''): Promise<boolean> {
        return this.withRow(app, itemKey, (rec) => {
            const next = applyResolve(rec, committed, this.now(), note)
            return { out: next !== null, next }
        })
    }

    async status(app: string, itemKey: string): Promise<LeaseRecord | null> {
        return readRow(this.paths(app, itemKey).row)
    }
}

async function readRow(path: string): Promise<LeaseRecord | null> {
    let text: string
    try {
        text = await readFile(path, 'utf8')
    } catch (err) {
        if ((err as NodeJS.ErrnoException).code === 'ENOENT') return null
        throw err
    }
    return JSON.parse(text) as LeaseRecord
}

async function writeSynced(path: string, text: string): Promise<void> {
    const fh = await open(path, 'wx')
    try {
        await fh.writeFile(text, 'utf8')
        await fh.sync()
    } finally {
        await fh.close()
    }
}

// ---------------------------------------------------------------------------
// RemoteWorkLease: workers on several machines
// ---------------------------------------------------------------------------

export interface RemoteWorkLeaseOptions {
    apiKey?: string | null
    workerId?: string
    ttlMs?: number
    /** Per-request timeout. */
    timeoutMs?: number
    fetch?: typeof fetch
}

/** A row on the wire: snake_case, times in epoch seconds. */
export interface WireLeaseRecord {
    app: string
    item_key: string
    holder: string
    fence: number
    state: LeaseState
    uncertain: boolean
    claimed_at: number
    expires_at: number
    committed_at: number | null
    note: string
}

export function recordToWire(rec: LeaseRecord): WireLeaseRecord {
    return {
        app: rec.app,
        item_key: rec.itemKey,
        holder: rec.holder,
        fence: rec.fence,
        state: rec.state,
        uncertain: rec.uncertain,
        claimed_at: rec.claimedAt / 1000,
        expires_at: rec.expiresAt / 1000,
        committed_at: rec.committedAt === null ? null : rec.committedAt / 1000,
        note: rec.note,
    }
}

const STATES: readonly string[] = ['PENDING', 'COMMITTED', 'RELEASED']
const DECISIONS: readonly string[] = ['GRANTED', 'TAKEOVER', 'WAIT', 'SKIP_COMMITTED', 'HELD_UNCERTAIN']

export function recordFromWire(raw: unknown): LeaseRecord | null {
    if (raw === null || raw === undefined) return null
    if (typeof raw !== 'object' || Array.isArray(raw)) throw new TypeError('a lease record is an object')
    const r = raw as Record<string, unknown>
    if (typeof r.state !== 'string' || !STATES.includes(r.state)) throw new TypeError(`unknown lease state ${String(r.state)}`)
    const num = (v: unknown, name: string): number => {
        const n = Number(v)
        if (!Number.isFinite(n)) throw new TypeError(`${name} is not a number`)
        return n
    }
    return {
        app: String(r.app ?? ''),
        itemKey: String(r.item_key ?? ''),
        holder: String(r.holder ?? ''),
        fence: num(r.fence, 'fence'),
        state: r.state as LeaseState,
        uncertain: Boolean(r.uncertain),
        claimedAt: num(r.claimed_at, 'claimed_at') * 1000,
        expiresAt: num(r.expires_at, 'expires_at') * 1000,
        committedAt: r.committed_at === null || r.committed_at === undefined ? null : num(r.committed_at, 'committed_at') * 1000,
        note: String(r.note ?? ''),
    }
}

/**
 * The `FileWorkLease` calls over HTTP, for workers on several machines. Each
 * call is one JSON request to `<baseUrl>/api/v1/leases/<verb>`, with
 * `Authorization: Bearer <apiKey>` when a key is given:
 *
 * - `POST claim` `{app, item_key, holder, ttl_s}` answers
 *   `{decision, fence, expires_at, previous_holder, record}`.
 * - `POST heartbeat` `{app, item_key, holder, fence, ttl_s}`, `POST commit`
 *   and `POST uncertain` `{..., note}`, and `POST release`
 *   `{..., note, even_if_uncertain}` answer `{"ok": true}`, or 409 when the
 *   claim no longer holds the item.
 * - `GET status?app=&item_key=` answers `{record}` (`null` when unknown).
 *
 * Times on the wire are epoch seconds. The server makes every decision with
 * the rules above. A network error or an unreadable answer on `claim` or
 * `status` throws `LeaseUnavailable`, so a dropped connection never reads as a
 * free item; on the fenced calls it returns false, which callers already
 * treat as a lost claim.
 */
export class RemoteWorkLease implements WorkLease {
    readonly baseUrl: string
    readonly workerId: string
    readonly ttlMs: number
    private readonly apiKey: string | null
    private readonly timeoutMs: number
    private readonly fetchImpl: typeof fetch

    constructor(baseUrl: string, options: RemoteWorkLeaseOptions = {}) {
        if (!baseUrl.trim()) throw new RangeError('baseUrl must not be empty')
        if (options.ttlMs !== undefined && !(options.ttlMs > 0)) throw new RangeError('ttlMs must be positive')
        this.baseUrl = baseUrl.replace(/\/+$/, '')
        this.apiKey = options.apiKey || null
        this.workerId = options.workerId ?? newWorkerId()
        this.ttlMs = options.ttlMs ?? 60_000
        this.timeoutMs = options.timeoutMs ?? 10_000
        this.fetchImpl = options.fetch ?? fetch
    }

    private async request(method: 'GET' | 'POST', verb: string, body: Record<string, unknown>): Promise<{ status: number; payload: unknown }> {
        let url = `${this.baseUrl}/api/v1/leases/${verb}`
        const headers: Record<string, string> = { Accept: 'application/json' }
        let data: string | undefined
        if (method === 'GET') {
            url += `?${new URLSearchParams(Object.entries(body).map(([k, v]): [string, string] => [k, String(v)]))}`
        } else {
            data = JSON.stringify(body)
            headers['Content-Type'] = 'application/json'
        }
        if (this.apiKey) headers.Authorization = `Bearer ${this.apiKey}`
        let resp: Response
        let text: string
        try {
            resp = await this.fetchImpl(url, { method, headers, body: data, signal: AbortSignal.timeout(this.timeoutMs) })
            text = await resp.text()
        } catch (err) {
            throw new LeaseUnavailable(`${method} ${url}: ${(err as Error).message}`)
        }
        try {
            return { status: resp.status, payload: text ? JSON.parse(text) : null }
        } catch {
            throw new LeaseUnavailable(`${method} ${url}: not JSON (${resp.status})`)
        }
    }

    async claim(app: string, itemKey: string, options: { ttlMs?: number } = {}): Promise<LeaseClaim> {
        const ttl = options.ttlMs ?? this.ttlMs
        const { status, payload } = await this.request('POST', 'claim', {
            app,
            item_key: itemKey,
            holder: this.workerId,
            ttl_s: ttl / 1000,
        })
        if (status !== 200 || !payload || typeof payload !== 'object') {
            throw new LeaseUnavailable(`claim answered ${status}: ${JSON.stringify(payload)}`)
        }
        const p = payload as Record<string, unknown>
        if (typeof p.decision !== 'string' || !DECISIONS.includes(p.decision)) {
            throw new LeaseUnavailable(`claim answer has no known decision: ${JSON.stringify(p.decision)}`)
        }
        let record: LeaseRecord | null
        try {
            record = recordFromWire(p.record)
        } catch (err) {
            throw new LeaseUnavailable(`claim answer can't be read: ${(err as Error).message}`)
        }
        const decision = p.decision as ClaimDecision
        const fence = Number(p.fence ?? 0)
        const expires = Number(p.expires_at ?? 0)
        if (!Number.isFinite(fence) || !Number.isFinite(expires)) throw new LeaseUnavailable('claim answer has a bad fence or expiry')
        if ((decision === 'GRANTED' || decision === 'TAKEOVER') && fence < 1) {
            throw new LeaseUnavailable('claim granted without a fence')
        }
        return {
            app,
            itemKey,
            holder: this.workerId,
            decision,
            fence,
            expiresAt: expires * 1000,
            previousHolder: String(p.previous_holder ?? ''),
            record,
        }
    }

    private async held(claim: LeaseClaim, verb: HeldVerb, extra: Record<string, unknown>): Promise<boolean> {
        if (!isGranted(claim)) return false
        try {
            const { status, payload } = await this.request('POST', verb, {
                app: claim.app,
                item_key: claim.itemKey,
                holder: claim.holder,
                fence: claim.fence,
                ...extra,
            })
            return status === 200 && !!payload && typeof payload === 'object' && (payload as { ok?: unknown }).ok === true
        } catch (err) {
            if (err instanceof LeaseUnavailable) return false
            throw err
        }
    }

    heartbeat(claim: LeaseClaim, options: { ttlMs?: number } = {}): Promise<boolean> {
        return this.held(claim, 'heartbeat', { ttl_s: (options.ttlMs ?? this.ttlMs) / 1000 })
    }

    commit(claim: LeaseClaim, note = ''): Promise<boolean> {
        return this.held(claim, 'commit', { note })
    }

    release(claim: LeaseClaim, options: ReleaseOptions = {}): Promise<boolean> {
        return this.held(claim, 'release', { note: options.note ?? '', even_if_uncertain: options.evenIfUncertain ?? false })
    }

    markUncertain(claim: LeaseClaim, note = ''): Promise<boolean> {
        return this.held(claim, 'uncertain', { note })
    }

    async status(app: string, itemKey: string): Promise<LeaseRecord | null> {
        const { status, payload } = await this.request('GET', 'status', { app, item_key: itemKey })
        if (status !== 200 || !payload || typeof payload !== 'object') {
            throw new LeaseUnavailable(`status answered ${status}: ${JSON.stringify(payload)}`)
        }
        try {
            return recordFromWire((payload as { record?: unknown }).record)
        } catch (err) {
            throw new LeaseUnavailable(`status answer can't be read: ${(err as Error).message}`)
        }
    }
}
