import { createHmac, randomUUID } from 'node:crypto'
import { mkdir, open, readFile, rename, rm } from 'node:fs/promises'
import { hostname } from 'node:os'
import { join } from 'node:path'

import { canonicalItemKey, sha256Hex } from './canonical.js'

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
    /**
     * Reserve the one save on this claim: in one step, mark the row uncertain
     * only when the claim still holds it and it is not uncertain yet. False
     * when the claim was lost or a save is already reserved or in doubt.
     * `settleOnce` sends a save only after this returns true, so two callers
     * with one claim (two processes, two copies of this module) can't both
     * send it.
     */
    reserve(claim: LeaseClaim, note?: string): Promise<boolean>
    status(app: string, itemKey: string): Promise<LeaseRecord | null>
}

/** The lease could not be reached, or gave an answer that isn't one. A claim never reads this as free. */
export class LeaseUnavailable extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'LeaseUnavailable'
    }
}

/** The lease is set up wrong (no HMAC key, an app name the server won't take). Nothing was sent. */
export class LeaseConfigError extends LeaseUnavailable {
    constructor(message: string) {
        super(message)
        this.name = 'LeaseConfigError'
    }
}

/** The holders openadapt-cloud's lease API accepts. */
const WIRE_HOLDER = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/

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
    if (rec !== null && !STATES.includes(rec.state)) throw new LeaseUnavailable(`unknown lease state ${String(rec.state)}`)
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

export type HeldVerb = 'heartbeat' | 'commit' | 'release' | 'uncertain' | 'reserve'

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
        case 'reserve':
            // Clear to in flight, or refused: the row can't already be in doubt.
            if (rec.uncertain) return null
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
    /** How long one call waits for the item's lock before giving up. */
    lockTimeoutMs?: number
    /** A wall clock shared by every worker, since expiry times are compared across processes. */
    now?: () => number
}

interface LockOwner {
    pid: number
    host: string
    /** Random per acquisition, so a holder only ever removes its own lock. */
    token: string
}

/**
 * A work lease kept in a directory: one JSON file per item, named by the
 * SHA-256 of `(app, itemKey)`. Each call takes the item's lock (a directory
 * made with `mkdir`, which only one process can create), reads the row,
 * applies the rule, writes a temporary file, syncs it and renames it over the
 * row. Any number of processes on this machine may share the directory. A
 * lock left by a crashed process is never broken automatically: calls on that
 * item throw `LeaseUnavailable` until a person removes it. For workers on
 * several machines, use `RemoteWorkLease`.
 */
export class FileWorkLease implements WorkLease {
    readonly dir: string
    readonly workerId: string
    readonly ttlMs: number
    private readonly lockTimeoutMs: number
    private readonly now: () => number

    constructor(dir: string, options: FileWorkLeaseOptions = {}) {
        if (options.ttlMs !== undefined && !(options.ttlMs > 0)) throw new RangeError('ttlMs must be positive')
        this.dir = dir
        this.workerId = options.workerId ?? newWorkerId()
        this.ttlMs = options.ttlMs ?? 60_000
        this.lockTimeoutMs = options.lockTimeoutMs ?? 30_000
        this.now = options.now ?? Date.now
    }

    private paths(app: string, itemKey: string): { row: string; lock: string } {
        const name = sha256Hex(`${app}\n${itemKey}`).slice(0, 40)
        return { row: join(this.dir, `${name}.json`), lock: join(this.dir, `${name}.lock`) }
    }

    /**
     * Take the item's lock and return this acquisition's token. A lock is
     * never broken by this class: moving another process's lock aside and
     * checking it afterwards can't be made one step, so a recovery could move
     * a live owner's lock and let two calls in. A lock whose owner is gone
     * (its process on this machine no longer runs) throws `LeaseUnavailable`
     * at once, naming the directory to remove after checking; any other held
     * lock is waited for until `lockTimeoutMs`.
     */
    private async lock(lockDir: string): Promise<string> {
        await mkdir(this.dir, { recursive: true })
        const deadline = Date.now() + this.lockTimeoutMs
        let wait = 2
        for (;;) {
            const token = randomUUID()
            try {
                await mkdir(lockDir)
            } catch (err) {
                if ((err as NodeJS.ErrnoException).code !== 'EEXIST') throw err
                const dead = await this.deadOwner(lockDir)
                if (dead !== null) {
                    throw new LeaseUnavailable(
                        `lock ${lockDir} was left by process ${dead}, which no longer runs; nothing was done. ` +
                            'Check that no worker uses this lease directory, then remove the lock directory',
                    )
                }
                if (Date.now() >= deadline) throw new LeaseUnavailable(`lock ${lockDir} was not free in ${this.lockTimeoutMs} ms`)
                await sleep(wait + Math.random() * wait)
                wait = Math.min(wait * 2, 50)
                continue
            }
            const owner: LockOwner = { pid: process.pid, host: hostname(), token }
            await writeSynced(join(lockDir, 'owner'), JSON.stringify(owner))
            return token
        }
    }

    private async readOwner(lockDir: string): Promise<LockOwner | null> {
        try {
            const owner = JSON.parse(await readFile(join(lockDir, 'owner'), 'utf8')) as Partial<LockOwner>
            if (typeof owner?.pid !== 'number' || typeof owner.host !== 'string') return null
            return { pid: owner.pid, host: owner.host, token: typeof owner.token === 'string' ? owner.token : '' }
        } catch {
            return null
        }
    }

    /** The pid of a lock owner on this machine whose process is gone, or null. */
    private async deadOwner(lockDir: string): Promise<number | null> {
        const owner = await this.readOwner(lockDir)
        if (!owner || owner.host !== hostname() || owner.pid === process.pid) return null
        try {
            process.kill(owner.pid, 0)
            return null
        } catch (err) {
            return (err as NodeJS.ErrnoException).code === 'ESRCH' ? owner.pid : null
        }
    }

    /** Remove the lock only if it is still the one this call took. */
    private async unlock(lockDir: string, token: string): Promise<void> {
        const owner = await this.readOwner(lockDir)
        if (owner?.token === token) await rm(lockDir, { recursive: true, force: true })
    }

    private async withRow<T>(
        app: string,
        itemKey: string,
        change: (rec: LeaseRecord | null) => { out: T; next: LeaseRecord | null },
    ): Promise<T> {
        const { row, lock } = this.paths(app, itemKey)
        const token = await this.lock(lock)
        try {
            const rec = await readRow(row)
            const { out, next } = change(rec)
            if (next !== null) {
                const tmp = `${row}.${process.pid}.${randomUUID()}.tmp`
                await writeSynced(tmp, JSON.stringify(next))
                if ((await this.readOwner(lock))?.token !== token) {
                    await rm(tmp, { force: true })
                    throw new LeaseUnavailable(`lock ${lock} was taken from this call; nothing was written`)
                }
                await rename(tmp, row)
            }
            return out
        } finally {
            await this.unlock(lock, token)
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

    reserve(claim: LeaseClaim, note = ''): Promise<boolean> {
        return this.held(claim, 'reserve', { note })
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
    let raw: unknown
    try {
        raw = JSON.parse(text)
    } catch {
        throw new LeaseUnavailable(`lease row ${path} is not JSON`)
    }
    return checkRecord(raw, path)
}

/** A stored row, checked field by field. A row that isn't one is never read as free. */
function checkRecord(raw: unknown, where: string): LeaseRecord {
    const r = raw as Record<string, unknown>
    const bad = (why: string) => new LeaseUnavailable(`lease row ${where} can't be used: ${why}`)
    if (!r || typeof r !== 'object' || Array.isArray(r)) throw bad('not an object')
    if (typeof r.state !== 'string' || !STATES.includes(r.state)) throw bad(`unknown state ${JSON.stringify(r.state)}`)
    if (typeof r.app !== 'string' || typeof r.itemKey !== 'string' || typeof r.holder !== 'string') throw bad('app, itemKey or holder missing')
    if (typeof r.fence !== 'number' || !Number.isSafeInteger(r.fence) || r.fence < 1) throw bad('fence is not a positive integer')
    if (typeof r.uncertain !== 'boolean') throw bad('uncertain is not a boolean')
    for (const k of ['claimedAt', 'expiresAt'] as const) if (typeof r[k] !== 'number' || !Number.isFinite(r[k])) throw bad(`${k} is not a number`)
    if (r.committedAt !== null && (typeof r.committedAt !== 'number' || !Number.isFinite(r.committedAt))) throw bad('committedAt is not a number')
    if (typeof r.note !== 'string') throw bad('note is not text')
    return r as unknown as LeaseRecord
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
    /**
     * The key for the item-key HMAC (UTF-8 text or bytes, at least 16 bytes).
     * Default `OPENADAPT_LEASE_HMAC_KEY`. The server stores only
     * `HMAC-SHA256(key, canonicalItemKey(itemKey))`, so it never sees a
     * record's name or number; every worker that shares the lease needs the
     * same key, and the server must not have it.
     */
    hmacKey?: string | Uint8Array
    workerId?: string
    ttlMs?: number
    /** Per-request timeout. */
    timeoutMs?: number
    fetch?: typeof fetch
}

/** A row on the wire: snake_case, times as ISO-8601 strings (epoch seconds are read too). */
export interface WireLeaseRecord {
    app: string
    item_key: string
    holder: string
    fence: number
    state: LeaseState
    uncertain: boolean
    claimed_at: string
    expires_at: string
    committed_at: string | null
    note: string
}

export function recordToWire(rec: LeaseRecord): WireLeaseRecord {
    const iso = (ms: number) => new Date(ms).toISOString()
    return {
        app: rec.app,
        item_key: rec.itemKey,
        holder: rec.holder,
        fence: rec.fence,
        state: rec.state,
        uncertain: rec.uncertain,
        claimed_at: iso(rec.claimedAt),
        expires_at: iso(rec.expiresAt),
        committed_at: rec.committedAt === null ? null : iso(rec.committedAt),
        note: rec.note,
    }
}

/** A wire time in epoch milliseconds: an ISO-8601 string, or a number of epoch seconds. */
export function wireTimeMs(value: unknown, name: string): number {
    if (typeof value === 'number' && Number.isFinite(value)) return value * 1000
    if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}T/.test(value)) {
        const ms = Date.parse(value)
        if (Number.isFinite(ms)) return ms
    }
    throw new TypeError(`${name} is not an ISO-8601 time or epoch seconds: ${JSON.stringify(value)}`)
}

const STATES: readonly string[] = ['PENDING', 'COMMITTED', 'RELEASED']
const DECISIONS: readonly string[] = ['GRANTED', 'TAKEOVER', 'WAIT', 'SKIP_COMMITTED', 'HELD_UNCERTAIN']

export function recordFromWire(raw: unknown): LeaseRecord | null {
    if (raw === null || raw === undefined) return null
    if (typeof raw !== 'object' || Array.isArray(raw)) throw new TypeError('a lease record is an object')
    const r = raw as Record<string, unknown>
    if (typeof r.state !== 'string' || !STATES.includes(r.state)) throw new TypeError(`unknown lease state ${String(r.state)}`)
    if (typeof r.fence !== 'number' || !Number.isSafeInteger(r.fence) || r.fence < 0) throw new TypeError('fence is not an integer')
    if (typeof r.uncertain !== 'boolean') throw new TypeError('uncertain is not a boolean')
    return {
        app: String(r.app ?? ''),
        itemKey: String(r.item_key ?? ''),
        holder: String(r.holder ?? ''),
        fence: r.fence,
        state: r.state as LeaseState,
        uncertain: r.uncertain,
        claimedAt: wireTimeMs(r.claimed_at, 'claimed_at'),
        expiresAt: wireTimeMs(r.expires_at, 'expires_at'),
        committedAt: r.committed_at === null || r.committed_at === undefined ? null : wireTimeMs(r.committed_at, 'committed_at'),
        note: String(r.note ?? ''),
    }
}

/** What the lease server accepts, from openadapt-cloud's `/api/v1/leases`. */
export const WIRE_ITEM_KEY = /^[0-9a-f]{64}$/
export const WIRE_APP = /^[a-z0-9][a-z0-9._:-]{0,99}$/
export const WIRE_NOTE = /^[A-Za-z0-9_.:-]{0,64}$/
export const WIRE_TTL_S = { min: 1, max: 3600 } as const

/** The bytes of an HMAC key, or a `LeaseConfigError` when there is none or it is too short. */
export function leaseHmacKey(key: string | Uint8Array | null | undefined): Buffer {
    const bytes = typeof key === 'string' ? Buffer.from(key, 'utf8') : key ? Buffer.from(key) : Buffer.alloc(0)
    if (bytes.length === 0) {
        throw new LeaseConfigError(
            'a remote work lease needs an HMAC key for item keys: pass hmacKey or set OPENADAPT_LEASE_HMAC_KEY ' +
                '(the same secret on every worker, never on the server); nothing was sent',
        )
    }
    if (bytes.length < 16) throw new LeaseConfigError('the lease HMAC key must be at least 16 bytes; nothing was sent')
    return bytes
}

/** `HMAC-SHA256(key, canonicalItemKey(itemKey))` as lowercase hex: the only form of an item key that leaves this computer. */
export function leaseItemDigest(key: string | Uint8Array, itemKey: string): string {
    const canonical = canonicalItemKey(itemKey)
    if (!canonical) throw new LeaseConfigError('the item key is empty; nothing was sent')
    return createHmac('sha256', leaseHmacKey(key)).update(canonical, 'utf8').digest('hex')
}

/** The app name as the server takes it: trimmed and lower-cased, or a `LeaseConfigError`. */
export function wireApp(app: string): string {
    const out = String(app).trim().toLowerCase()
    if (!WIRE_APP.test(out)) {
        throw new LeaseConfigError(
            `app ${JSON.stringify(out)} is not a lease code (a-z, 0-9, then up to 99 of a-z 0-9 . _ : -); nothing was sent`,
        )
    }
    return out
}

/** A note as the server takes it. Free text could carry a name, so anything else is sent as `redacted`. */
export function wireNote(note: string | undefined): string {
    const text = note ?? ''
    return WIRE_NOTE.test(text) ? text : 'redacted'
}

/** A TTL in whole-or-fractional seconds, inside the server's 1..3600 range. */
export function wireTtlS(ttlMs: number): number {
    return Math.min(WIRE_TTL_S.max, Math.max(WIRE_TTL_S.min, ttlMs / 1000))
}

/**
 * The `FileWorkLease` calls over HTTP, for workers on several machines,
 * against openadapt-cloud's lease API. Each call is one JSON request to
 * `<baseUrl>/api/v1/leases/<verb>`, with `Authorization: Bearer <apiKey>`
 * when a key is given:
 *
 * - `POST claim` `{app, item_key, holder, ttl_s}` answers
 *   `{decision, granted, fence, expires_at, previous_holder, record}`.
 * - `POST heartbeat` `{app, item_key, holder, fence, ttl_s}`, `POST commit`,
 *   `POST uncertain` and `POST reserve` `{..., note}`, and `POST release`
 *   `{..., note, even_if_uncertain}` answer `{"ok": true, record}`, or 409
 *   (404 for an unknown item) with `{"ok": false, reason, record}`.
 * - `GET status?app=&item_key=` answers `{record}` (`null` when unknown).
 *
 * `reserve` is `uncertain` that the server refuses (409, reason
 * `already_uncertain` or `expired`) when the row is already uncertain or the
 * claim has run out, done in one transaction. openadapt-cloud serves it from
 * openadapt-cloud#631 (`src/lib/workLeaseRoutes.ts`, `handleReserve`). A
 * server without the route answers 404 with no lease answer: `reserve`
 * throws `LeaseUnavailable` saying so, and no save is sent.
 *
 * What is sent is what the server accepts, and no more: `item_key` is
 * `leaseItemDigest(hmacKey, itemKey)` (64 lowercase hex), `app` is trimmed
 * and lower-cased, `note` is a short code (`wireNote`), and `ttl_s` is kept
 * inside 1..3600. Times come back as ISO-8601 strings. The server makes
 * every decision with the rules above. A network error or an unreadable
 * answer on `claim`, `status`, `reserve` or `commit` throws
 * `LeaseUnavailable`: a dropped connection never reads as a free item, and a
 * lost commit answer is checked against the row (settleOnce reads it), since
 * the commit may have landed. On `heartbeat`, `uncertain` and `release` it
 * returns false, which callers already treat as a lost claim.
 */
export class RemoteWorkLease implements WorkLease {
    readonly baseUrl: string
    readonly workerId: string
    readonly ttlMs: number
    private readonly apiKey: string | null
    private readonly hmacKey: Buffer
    private readonly timeoutMs: number
    private readonly fetchImpl: typeof fetch

    constructor(baseUrl: string, options: RemoteWorkLeaseOptions = {}) {
        if (!baseUrl.trim()) throw new RangeError('baseUrl must not be empty')
        if (options.ttlMs !== undefined && !(options.ttlMs > 0)) throw new RangeError('ttlMs must be positive')
        const holder = options.workerId ?? newWorkerId()
        // The server refuses any other holder, after the request was sent; refuse it here first.
        if (!WIRE_HOLDER.test(holder)) {
            throw new LeaseConfigError(`workerId ${JSON.stringify(holder)} must be 1-128 of A-Z a-z 0-9 . _ : - and start with a letter or digit`)
        }
        this.baseUrl = baseUrl.replace(/\/+$/, '')
        this.apiKey = options.apiKey || null
        this.hmacKey = leaseHmacKey(options.hmacKey ?? process.env.OPENADAPT_LEASE_HMAC_KEY)
        this.workerId = holder
        this.ttlMs = options.ttlMs ?? 60_000
        this.timeoutMs = options.timeoutMs ?? 10_000
        this.fetchImpl = options.fetch ?? fetch
    }

    /** The `app` and `item_key` this lease sends for an item. */
    wireKey(app: string, itemKey: string): { app: string; item_key: string } {
        return { app: wireApp(app), item_key: leaseItemDigest(this.hmacKey, itemKey) }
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
            throw new LeaseUnavailable(`${method} ${this.baseUrl}/api/v1/leases/${verb}: ${(err as Error).message}`)
        }
        try {
            return { status: resp.status, payload: text ? JSON.parse(text) : null }
        } catch {
            throw new LeaseUnavailable(`${method} ${this.baseUrl}/api/v1/leases/${verb}: not JSON (${resp.status})`)
        }
    }

    async claim(app: string, itemKey: string, options: { ttlMs?: number } = {}): Promise<LeaseClaim> {
        const ttl = options.ttlMs ?? this.ttlMs
        const { status, payload } = await this.request('POST', 'claim', {
            ...this.wireKey(app, itemKey),
            holder: this.workerId,
            ttl_s: wireTtlS(ttl),
        })
        if (status !== 200 || !payload || typeof payload !== 'object') {
            throw new LeaseUnavailable(`claim answered ${status}: ${JSON.stringify(payload)}`)
        }
        const p = payload as Record<string, unknown>
        if (typeof p.decision !== 'string' || !DECISIONS.includes(p.decision)) {
            throw new LeaseUnavailable(`claim answer has no known decision: ${JSON.stringify(p.decision)}`)
        }
        let record: LeaseRecord | null
        let expiresAt = 0
        try {
            record = recordFromWire(p.record)
            if (p.expires_at !== null && p.expires_at !== undefined) expiresAt = wireTimeMs(p.expires_at, 'expires_at')
        } catch (err) {
            throw new LeaseUnavailable(`claim answer can't be read: ${(err as Error).message}`)
        }
        const decision = p.decision as ClaimDecision
        const fence = p.fence ?? 0
        if (typeof fence !== 'number' || !Number.isSafeInteger(fence)) throw new LeaseUnavailable('claim answer has a bad fence')
        const granted = decision === 'GRANTED' || decision === 'TAKEOVER'
        if (granted && (fence < 1 || expiresAt <= 0)) throw new LeaseUnavailable('claim granted without a fence or an expiry')
        if (typeof p.granted === 'boolean' && p.granted !== granted) {
            throw new LeaseUnavailable(`claim answer says granted=${p.granted} with decision ${decision}`)
        }
        return {
            app,
            itemKey,
            holder: this.workerId,
            decision,
            fence,
            expiresAt,
            previousHolder: String(p.previous_holder ?? ''),
            record,
        }
    }

    /**
     * A fenced call. `true` on `{"ok": true}`; `false` on the server's
     * refusal (a 409 or 404 with `{"ok": false}`). Anything else (no answer,
     * a dropped connection, a 5xx, an answer in another shape) is not an
     * answer: `strict` calls throw `LeaseUnavailable`, since the server may
     * have done it; the others return false.
     */
    private async held(claim: LeaseClaim, verb: HeldVerb, extra: Record<string, unknown>, strict = false): Promise<boolean> {
        if (!isGranted(claim)) return false
        const where = `POST ${this.baseUrl}/api/v1/leases/${verb}`
        let status: number
        let payload: unknown
        try {
            ;({ status, payload } = await this.request('POST', verb, {
                ...this.wireKey(claim.app, claim.itemKey),
                holder: claim.holder,
                fence: claim.fence,
                ...extra,
            }))
        } catch (err) {
            if (err instanceof LeaseUnavailable && !strict) return false
            throw err
        }
        const ok = !!payload && typeof payload === 'object' ? (payload as { ok?: unknown }).ok : undefined
        if (status === 200 && ok === true) return true
        if ((status === 409 || status === 404) && ok === false) return false
        if (!strict) return false
        if (status === 404) {
            const since = verb === 'reserve' ? ' (openadapt-cloud serves it from openadapt-cloud#631)' : ''
            throw new LeaseUnavailable(`${where}: 404 without a lease answer; this server has no ${verb} route${since}`)
        }
        throw new LeaseUnavailable(`${where}: answered ${status} without a lease answer (${JSON.stringify(payload)})`)
    }

    heartbeat(claim: LeaseClaim, options: { ttlMs?: number } = {}): Promise<boolean> {
        return this.held(claim, 'heartbeat', { ttl_s: wireTtlS(options.ttlMs ?? this.ttlMs) })
    }

    /** Throws `LeaseUnavailable` when the server's answer was lost: the commit may have landed, so read the row. */
    commit(claim: LeaseClaim, note = ''): Promise<boolean> {
        return this.held(claim, 'commit', { note: wireNote(note) }, true)
    }

    release(claim: LeaseClaim, options: ReleaseOptions = {}): Promise<boolean> {
        return this.held(claim, 'release', { note: wireNote(options.note), even_if_uncertain: options.evenIfUncertain ?? false })
    }

    markUncertain(claim: LeaseClaim, note = ''): Promise<boolean> {
        return this.held(claim, 'uncertain', { note: wireNote(note) })
    }

    /**
     * `POST /api/v1/leases/reserve`, served by openadapt-cloud from
     * openadapt-cloud#631. Throws `LeaseUnavailable` on a server without the
     * route, or when the answer was lost; settleOnce then sends nothing.
     */
    reserve(claim: LeaseClaim, note = ''): Promise<boolean> {
        return this.held(claim, 'reserve', { note: wireNote(note) }, true)
    }

    async status(app: string, itemKey: string): Promise<LeaseRecord | null> {
        const { app: wireApp, item_key: wireItemKey } = this.wireKey(app, itemKey)
        const { status, payload } = await this.request('GET', 'status', { app: wireApp, item_key: wireItemKey })
        if (
            status !== 200 ||
            !payload ||
            typeof payload !== 'object' ||
            Array.isArray(payload) ||
            !Object.hasOwn(payload, 'record')
        ) {
            throw new LeaseUnavailable(`status answered ${status}: ${JSON.stringify(payload)}`)
        }
        const obj = payload as Record<string, unknown>
        if (
            typeof obj.app !== 'string' ||
            obj.app !== wireApp ||
            typeof obj.item_key !== 'string' ||
            obj.item_key !== wireItemKey
        ) {
            throw new LeaseUnavailable('status answer does not match requested app and item_key')
        }
        const raw = obj.record
        if (raw === null) return null
        if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
            throw new LeaseUnavailable('status record is not an object')
        }
        const rawObj = raw as Record<string, unknown>
        if (
            typeof rawObj.app !== 'string' ||
            rawObj.app !== wireApp ||
            typeof rawObj.item_key !== 'string' ||
            rawObj.item_key !== wireItemKey
        ) {
            throw new LeaseUnavailable('status record does not match requested app and item_key')
        }
        try {
            const parsed = recordFromWire(raw)
            if (!parsed || parsed.app !== wireApp || parsed.itemKey !== wireItemKey) {
                throw new Error('record does not match requested app and item_key')
            }
            return parsed
        } catch (err) {
            throw new LeaseUnavailable(`status answer can't be read: ${(err as Error).message}`)
        }
    }
}
