// One process in the cross-process race: wait for the start time, claim, print the decision.
import { FileWorkLease } from '../src/lease.js'

const [dir, startAt] = process.argv.slice(2)
const lease = new FileWorkLease(dir as string, { ttlMs: 60_000 })
while (Date.now() < Number(startAt)) {
    // Spin so every process calls claim within the same millisecond or two.
}
const claim = await lease.claim('crm', 'c-1001')
process.stdout.write(`${claim.decision} ${claim.fence}\n`)
