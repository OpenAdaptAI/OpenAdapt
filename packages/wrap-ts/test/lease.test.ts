import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { mkdirSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

import { FileWorkLease, isGranted, waitForItem } from '../src/lease.js'
import { tempDir } from './helpers.js'

const run = promisify(execFile)

test('the claim rules: grant, wait, take over an expired claim, refuse the old holder', async (t) => {
    const dir = tempDir(t)
    let now = 1_000_000
    const a = new FileWorkLease(dir, { workerId: 'a', ttlMs: 1000, now: () => now })
    const b = new FileWorkLease(dir, { workerId: 'b', ttlMs: 1000, now: () => now })

    const first = await a.claim('crm', 'k')
    assert.equal(first.decision, 'GRANTED')
    assert.equal(first.fence, 1)
    const blocked = await b.claim('crm', 'k')
    assert.equal(blocked.decision, 'WAIT')
    assert.equal(blocked.record?.holder, 'a')

    now += 1001
    const taken = await b.claim('crm', 'k')
    assert.equal(taken.decision, 'TAKEOVER')
    assert.equal(taken.fence, 2)
    assert.equal(taken.previousHolder, 'a')
    assert.equal(await a.heartbeat(first), false, 'the old holder lost the claim')
    assert.equal(await a.commit(first), false)
    assert.equal(await b.commit(taken, 'saved'), true)
    assert.equal((await a.claim('crm', 'k')).decision, 'SKIP_COMMITTED')
})

test('an uncertain save is never taken over, and release needs evenIfUncertain', async (t) => {
    const dir = tempDir(t)
    let now = 0
    const a = new FileWorkLease(dir, { workerId: 'a', ttlMs: 1000, now: () => now })
    const b = new FileWorkLease(dir, { workerId: 'b', ttlMs: 1000, now: () => now })
    const claim = await a.claim('crm', 'k')
    assert.equal(await a.markUncertain(claim, 'save sent'), true)
    now += 60_000
    assert.equal((await b.claim('crm', 'k')).decision, 'HELD_UNCERTAIN')
    assert.equal(await a.release(claim), false)
    assert.equal(await a.release(claim, { evenIfUncertain: true, note: 'never sent' }), true)
    assert.equal((await b.claim('crm', 'k')).decision, 'GRANTED')
})

test('resolve settles an uncertain item whoever holds it', async (t) => {
    const dir = tempDir(t)
    const a = new FileWorkLease(dir, { workerId: 'a' })
    const claim = await a.claim('crm', 'k')
    await a.markUncertain(claim)
    const operator = new FileWorkLease(dir, { workerId: 'operator' })
    assert.equal(await operator.resolve('crm', 'k', true, 'seen in the app'), true)
    const row = await operator.status('crm', 'k')
    assert.equal(row?.state, 'COMMITTED')
    assert.equal(row?.note, 'seen in the app')
    assert.equal(await operator.resolve('crm', 'k', false), false, 'only a pending item can be resolved')
})

test('waitForItem returns once the holder commits', async (t) => {
    const dir = tempDir(t)
    const a = new FileWorkLease(dir, { workerId: 'a' })
    const b = new FileWorkLease(dir, { workerId: 'b' })
    const claim = await a.claim('crm', 'k')
    setTimeout(() => void a.commit(claim), 30)
    const row = await waitForItem(b, 'crm', 'k', { timeoutMs: 2000, pollMs: 5 })
    assert.equal(row?.state, 'COMMITTED')
})

test('twenty async claims in one process: exactly one is granted', async (t) => {
    const dir = tempDir(t)
    const claims = await Promise.all(Array.from({ length: 20 }, (_, i) => new FileWorkLease(dir, { workerId: `w${i}` }).claim('crm', 'k')))
    assert.equal(claims.filter(isGranted).length, 1)
    assert.equal(claims.filter((c) => c.decision === 'WAIT').length, 19)
})

test('eight processes race for one item: exactly one is granted', async (t) => {
    const dir = tempDir(t)
    const worker = fileURLToPath(new URL('./claimWorker.js', import.meta.url))
    const startAt = Date.now() + 1500
    const outs = await Promise.all(Array.from({ length: 8 }, () => run(process.execPath, [worker, dir, String(startAt)])))
    const decisions = outs.map((o) => o.stdout.trim().split(' ')[0]).sort()
    assert.deepEqual(decisions, ['GRANTED', 'WAIT', 'WAIT', 'WAIT', 'WAIT', 'WAIT', 'WAIT', 'WAIT'])
})

test("a lock left by a process that died is never broken: calls refuse until a person removes it", async (t) => {
    const dir = tempDir(t)
    const lease = new FileWorkLease(dir, { workerId: 'a', lockTimeoutMs: 2000 })
    // Find the lock name the lease uses by claiming once, then plant a dead owner's lock.
    const first = await lease.claim('crm', 'dead')
    await lease.release(first)
    const { readdirSync } = await import('node:fs')
    const row = readdirSync(dir).find((f) => f.endsWith('.json')) as string
    const lockDir = join(dir, row.replace(/\.json$/, '.lock'))
    mkdirSync(lockDir)
    writeFileSync(join(lockDir, 'owner'), JSON.stringify({ pid: 2 ** 22 + 12345, host: (await import('node:os')).hostname() }))
    await assert.rejects(lease.claim('crm', 'dead'), /no longer runs; nothing was done/)
    rmSync(lockDir, { recursive: true })
    const again = await lease.claim('crm', 'dead')
    assert.equal(again.decision, 'GRANTED')
})
