import type { LeaseClaim, WorkLease } from './lease.js'

/** What one read of the screen after the save showed. */
export type ReadBack = 'PRESENT' | 'UNKNOWN'

/** What the save click itself reported. */
export type SubmitStatus = 'ACKED' | 'UNKNOWN' | 'NOT_SENT'

export type SettleOutcome =
    /** The record was seen after this save. */
    | 'COMMITTED'
    /** The save never left this computer; the lease was released. */
    | 'RETRY_SAFE'
    /** A save ran but the record never showed within the budget. The item stays held as uncertain. */
    | 'COMPLETED_UNVERIFIED'
    /** The claim was lost before the save; nothing was sent. */
    | 'WAIT'

export interface SettleResult {
    outcome: SettleOutcome
    reason: string
    submits: number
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
    /** Errors whose `code` means the request never left (default: connection refused). */
    notSentCodes?: readonly string[]
    sleep?: (ms: number) => Promise<void>
    now?: () => number
}

const defaultSleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/**
 * Send one save and decide what happened, as Python's
 * `BoundedSettleAndReconcile` does with `check_before_submit=False`.
 *
 * Before the click the claim is renewed and marked uncertain, so a worker that
 * stalled past its TTL can't save an item someone else now holds, and a save
 * that outlasts the TTL can't be taken over and sent again. The click is never
 * repeated. Afterwards `readBack` runs up to `maxPolls` times with growing
 * waits; `PRESENT` commits the lease. Anything else leaves the lease held as
 * uncertain until a person checks the record.
 */
export async function settleOnce(args: {
    submit: () => Promise<unknown>
    readBack: () => Promise<ReadBack>
    lease: WorkLease
    claim: LeaseClaim
    options?: SettleOptions
}): Promise<SettleResult> {
    const { submit, readBack, lease, claim } = args
    const o = args.options ?? {}
    const maxPolls = o.maxPolls ?? 4
    const backoff = o.backoff ?? 2
    if (maxPolls < 1) throw new RangeError('maxPolls must be at least 1')
    if (backoff < 1) throw new RangeError('backoff must be at least 1')
    const sleep = o.sleep ?? defaultSleep
    const now = o.now ?? Date.now
    const budget = o.budgetMs ?? 15_000
    const notSent = o.notSentCodes ?? ['ECONNREFUSED']
    const result = (fields: Partial<SettleResult> & Pick<SettleResult, 'outcome' | 'reason'>): SettleResult => ({
        submits: 0,
        submitStatus: null,
        readBacks: [],
        delaysMs: [],
        leaseCommitted: false,
        ...fields,
    })

    if (!((await lease.heartbeat(claim)) && (await lease.markUncertain(claim, 'submit in flight')))) {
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
        status = typeof code === 'string' && notSent.includes(code) ? 'NOT_SENT' : 'UNKNOWN'
        detail = `${(err as Error)?.name ?? 'Error'}: ${(err as Error)?.message ?? String(err)}`
    }

    if (status === 'NOT_SENT') {
        await lease.release(claim, { note: `not sent: ${detail}`, evenIfUncertain: true })
        return result({ outcome: 'RETRY_SAFE', reason: `the save was not sent (${detail})`, submits: 1, submitStatus: status })
    }

    await lease.markUncertain(claim, `settling after ${status} save`)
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
        await lease.heartbeat(claim)
        let seen: ReadBack
        try {
            seen = await readBack()
        } catch {
            seen = 'UNKNOWN'
        }
        reads.push(seen)
        if (seen === 'PRESENT') {
            const committed = await lease.commit(claim)
            return result({
                outcome: 'COMMITTED',
                reason: `record seen on read ${reads.length} after a ${status} save`,
                submits: 1,
                submitStatus: status,
                readBacks: reads,
                delaysMs: waited,
                leaseCommitted: committed,
            })
        }
    }

    const sum = waited.reduce((a, b) => a + b, 0)
    const how = status === 'ACKED' ? status : `${status} (${detail})`
    const reason = `${how} save; record not seen in ${reads.length} reads over ${(sum / 1000).toFixed(1)}s`
    await lease.markUncertain(claim, reason)
    return result({
        outcome: 'COMPLETED_UNVERIFIED',
        reason,
        submits: 1,
        submitStatus: status,
        readBacks: reads,
        delaysMs: waited,
    })
}
