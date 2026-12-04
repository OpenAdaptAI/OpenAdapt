import { holds, type LeaseClaim, type WorkLease } from './lease.js'

/** What one read of the screen after the save showed. */
export type ReadBack = 'PRESENT' | 'UNKNOWN'

/** What the save click itself reported. */
export type SubmitStatus = 'ACKED' | 'UNKNOWN' | 'NOT_SENT'

export type SettleOutcome =
    /** The record was seen after this save. */
    | 'COMMITTED'
    /** The save never left this computer (the click threw `SaveNotSent`); the lease was released. */
    | 'RETRY_SAFE'
    /** The record was seen, but the lease refused the commit: the claim was lost. The item is not marked saved. */
    | 'COMMIT_REFUSED'
    /** A save ran but the record never showed within the budget. The item stays held as uncertain. */
    | 'COMPLETED_UNVERIFIED'
    /** The claim was lost, or its row couldn't be read, before the save; nothing was sent. */
    | 'WAIT'
    /**
     * The claim was already marked uncertain: an earlier save on it may have
     * landed. Nothing was sent; a person must check the record and `resolve` it.
     */
    | 'NEEDS_RECONCILE'

export interface SettleResult {
    outcome: SettleOutcome
    reason: string
    /** Times the save callback was called: 0 or 1. */
    submits: number
    /**
     * True once the save callback was called and it may have sent the save:
     * false when it was never called or threw `SaveNotSent`. Independent of
     * how settling ended, so a lease error after the click can't hide it.
     */
    dispatched: boolean
    submitStatus: SubmitStatus | null
    readBacks: ReadBack[]
    delaysMs: number[]
    leaseCommitted: boolean
}

export interface SettleOptions {
    initialDelayMs?: number
    maxPolls?: number
    backoff?: number
    maxDelayMs?: number
    /** Polling stops once the next wait would pass this. */
    budgetMs?: number
    /**
     * Error `code`s that prove the save never left. Default none: an error
     * from the click callback can come after the write was sent (a refused
     * follow-up request, say), so only `SaveNotSent` or a code listed here
     * counts.
     */
    notSentCodes?: readonly string[]
    sleep?: (ms: number) => Promise<void>
    now?: () => number
}

/**
 * Throw this from a save callback only when you know nothing was sent (the
 * button was disabled, a check before the request failed). Then the lease is
 * released and the item may be retried. Any other error leaves it held.
 */
export class SaveNotSent extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'SaveNotSent'
    }
}

/** The note codes settleOnce writes to the lease. */
export const SETTLE_NOTES = {
    inFlight: 'submit_in_flight',
    notSent: 'not_sent',
    settling: 'settling',
    verified: 'save_verified',
    unverified: 'save_unverified',
} as const

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

// Claims with a settleOnce running in this process. Taken synchronously, before
// the first await, so two calls on one claim can't both read it as clear.
const inFlight = new Set<string>()

/**
 * Send one save and decide what happened, as Python's
 * `BoundedSettleAndReconcile` does with `check_before_submit=False`.
 *
 * The save is sent only from a clear claim. The claim's row is read first;
 * when it is already marked uncertain (an earlier save on it may have
 * landed), missing or unreadable, nothing is sent and the outcome is
 * `NEEDS_RECONCILE` or `WAIT`. A second call on a claim whose `settleOnce` is
 * still running in this process returns `WAIT` without reading anything. The
 * `WorkLease` interface has no compare-and-set, so this guard holds within
 * one process; a claim object copied to another process is not covered.
 *
 * Before the click the claim is renewed and marked uncertain, so a worker that
 * stalled past its TTL can't save an item someone else now holds, and a save
 * that outlasts the TTL can't be taken over and sent again. The click is never
 * repeated. A `SaveNotSent` releases the item. Afterwards `readBack` runs up to
 * `maxPolls` times with growing waits; `PRESENT` commits the lease. Anything
 * else leaves the lease held as uncertain until a person checks the record.
 * Once the click was sent, a lease error never throws: it ends as
 * `COMPLETED_UNVERIFIED`, or `COMMITTED` when the row shows this claim's commit.
 */
export async function settleOnce(args: {
    submit: () => Promise<unknown>
    readBack: () => Promise<ReadBack>
    lease: WorkLease
    claim: LeaseClaim
    options?: SettleOptions
}): Promise<SettleResult> {
    const { claim } = args
    const o = args.options ?? {}
    if ((o.maxPolls ?? 4) < 1) throw new RangeError('maxPolls must be at least 1')
    if ((o.backoff ?? 2) < 1) throw new RangeError('backoff must be at least 1')
    const id = JSON.stringify([claim.app, claim.itemKey, claim.holder, claim.fence])
    if (inFlight.has(id)) {
        return {
            outcome: 'WAIT',
            reason: 'a save on this claim is already being settled; nothing was sent',
            submits: 0,
            dispatched: false,
            submitStatus: null,
            readBacks: [],
            delaysMs: [],
            leaseCommitted: false,
        }
    }
    inFlight.add(id)
    try {
        return await settle(args, o)
    } finally {
        inFlight.delete(id)
    }
}

async function settle(
    args: { submit: () => Promise<unknown>; readBack: () => Promise<ReadBack>; lease: WorkLease; claim: LeaseClaim },
    o: SettleOptions,
): Promise<SettleResult> {
    const { submit, readBack, lease, claim } = args
    const maxPolls = o.maxPolls ?? 4
    const backoff = o.backoff ?? 2
    const sleep = o.sleep ?? defaultSleep
    const now = o.now ?? Date.now
    const budget = o.budgetMs ?? 15_000
    const notSent = o.notSentCodes ?? []
    const result = (fields: Partial<SettleResult> & Pick<SettleResult, 'outcome' | 'reason'>): SettleResult => ({
        submits: 0,
        dispatched: false,
        submitStatus: null,
        readBacks: [],
        delaysMs: [],
        leaseCommitted: false,
        ...fields,
    })
    // After the click, a lease call that throws must not hide that the save went out.
    const quietly = async <T>(call: () => Promise<T>, fallback: T): Promise<T> => {
        try {
            return await call()
        } catch {
            return fallback
        }
    }

    let row: Awaited<ReturnType<WorkLease['status']>>
    try {
        row = await lease.status(claim.app, claim.itemKey)
    } catch (err) {
        return result({ outcome: 'WAIT', reason: `the claim's row could not be read (${errorName(err)}); nothing was sent` })
    }
    if (!holds(row, claim)) return result({ outcome: 'WAIT', reason: 'the claim was lost before the save; nothing was sent' })
    if (row.uncertain) {
        return result({
            outcome: 'NEEDS_RECONCILE',
            reason: 'the claim is already marked uncertain by an earlier save that may have landed; nothing was sent',
        })
    }
    if (!((await lease.heartbeat(claim)) && (await lease.markUncertain(claim, SETTLE_NOTES.inFlight)))) {
        return result({ outcome: 'WAIT', reason: 'the claim was lost before the save' })
    }

    let status: SubmitStatus
    let detail: string
    try {
        await submit()
        status = 'ACKED'
        detail = 'ACKED'
    } catch (err) {
        const code = (err as NodeJS.ErrnoException)?.code
        status = err instanceof SaveNotSent || (typeof code === 'string' && notSent.includes(code)) ? 'NOT_SENT' : 'UNKNOWN'
        detail = errorName(err)
    }

    if (status === 'NOT_SENT') {
        if (await quietly(() => lease.release(claim, { note: SETTLE_NOTES.notSent, evenIfUncertain: true }), false)) {
            return result({ outcome: 'RETRY_SAFE', reason: `the save was not sent (${detail})`, submits: 1, submitStatus: status })
        }
        // Not released: the item stays held as uncertain, so a retry isn't safe yet.
        return result({
            outcome: 'COMPLETED_UNVERIFIED',
            reason: `the save was not sent (${detail}), but the lease could not be released; the item stays held`,
            submits: 1,
            submitStatus: status,
        })
    }

    const sent = { submits: 1, dispatched: true, submitStatus: status }
    await quietly(() => lease.markUncertain(claim, SETTLE_NOTES.settling), false)
    const reads: ReadBack[] = []
    const waited: number[] = []
    const started = now()
    let delay = Math.max(0, o.initialDelayMs ?? 500)
    for (let i = 0; i < maxPolls; i++) {
        const wait = Math.min(delay, o.maxDelayMs ?? 8_000)
        delay *= backoff
        if (now() - started + wait > budget) break
        if (wait > 0) await sleep(wait)
        waited.push(wait)
        await quietly(() => lease.heartbeat(claim), false)
        let seen: ReadBack
        try {
            seen = await readBack()
        } catch {
            seen = 'UNKNOWN'
        }
        reads.push(seen)
        if (seen === 'PRESENT') {
            let committed: boolean
            let lost = ''
            try {
                committed = await lease.commit(claim, SETTLE_NOTES.verified)
            } catch (err) {
                // The commit may have landed before its answer was lost: read the row.
                const after = await quietly(() => lease.status(claim.app, claim.itemKey), null)
                committed =
                    after !== null &&
                    after.state === 'COMMITTED' &&
                    after.holder === claim.holder &&
                    after.fence === claim.fence
                if (!committed) lost = errorName(err)
            }
            const base = `record seen on read ${reads.length} after a ${status} save`
            if (lost) {
                return result({
                    ...sent,
                    outcome: 'COMPLETED_UNVERIFIED',
                    reason: `${base}, but the lease commit failed (${lost}) and the row doesn't show it; the item stays held`,
                    readBacks: reads,
                    delaysMs: waited,
                })
            }
            return result({
                ...sent,
                outcome: committed ? 'COMMITTED' : 'COMMIT_REFUSED',
                reason: committed ? base : `${base}, but the lease refused the commit`,
                readBacks: reads,
                delaysMs: waited,
                leaseCommitted: committed,
            })
        }
    }

    const sum = waited.reduce((a, b) => a + b, 0)
    const how = status === 'ACKED' ? status : `${status} (${detail})`
    const reason = `${how} save; record not seen in ${reads.length} reads over ${(sum / 1000).toFixed(1)}s`
    await quietly(() => lease.markUncertain(claim, SETTLE_NOTES.unverified), false)
    return result({ ...sent, outcome: 'COMPLETED_UNVERIFIED', reason, readBacks: reads, delaysMs: waited })
}

function errorName(err: unknown): string {
    return `${(err as Error)?.name ?? 'Error'}: ${(err as Error)?.message ?? String(err)}`
}
