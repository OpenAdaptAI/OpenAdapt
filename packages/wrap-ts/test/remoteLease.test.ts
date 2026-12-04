import assert from 'node:assert/strict'
import { test } from 'node:test'

import { LeaseUnavailable, RemoteWorkLease, autoCompile, generateSigningKey, isGranted } from '../src/index.js'
import { FakeFormApp, close, formAgent, leaseServer, listen, tempDir } from './helpers.js'

const ADA = { name: 'Ada Lovelace', email: 'ada@example.com', contact_id: 'C-1001' }
const GRACE = { name: 'Grace Hopper', email: 'grace@example.com', contact_id: 'C-1002' }
const FAST = { initialDelayMs: 0, maxPolls: 2, budgetMs: 1000 }

test('ten workers claim one item over HTTP: exactly one is granted, with the bearer key sent', async (t) => {
    const { server, auth } = leaseServer({ apiKey: 'k-123' })
    const url = await listen(server)
    t.after(() => close(server))
    const claims = await Promise.all(
        Array.from({ length: 10 }, (_, i) => new RemoteWorkLease(url, { apiKey: 'k-123', workerId: `w${i}` }).claim('crm', 'c-1')),
    )
    assert.equal(claims.filter(isGranted).length, 1)
    assert.ok(claims.filter((c) => !isGranted(c)).every((c) => c.decision === 'WAIT' && c.record?.state === 'PENDING'))
    assert.ok(auth.every((a) => a === 'Bearer k-123'))
})

test('fenced calls: commit by a stale claim is refused; status reads the row', async (t) => {
    const { server } = leaseServer()
    const url = await listen(server)
    t.after(() => close(server))
    const a = new RemoteWorkLease(url, { workerId: 'a', ttlMs: 50 })
    const b = new RemoteWorkLease(url, { workerId: 'b', ttlMs: 60_000 })
    const old = await a.claim('crm', 'c-1')
    await new Promise((r) => setTimeout(r, 80))
    const taken = await b.claim('crm', 'c-1')
    assert.equal(taken.decision, 'TAKEOVER')
    assert.equal(await a.commit(old), false)
    assert.equal(await b.markUncertain(taken, 'sent'), true)
    assert.equal(await b.release(taken), false, 'release refused while uncertain')
    assert.equal(await b.commit(taken, 'seen'), true)
    const row = await a.status('crm', 'c-1')
    assert.equal(row?.state, 'COMMITTED')
    assert.equal(row?.holder, 'b')
    assert.equal(row?.fence, 2)
    assert.ok(Math.abs((row?.committedAt ?? 0) - Date.now()) < 5000, 'times come back in milliseconds')
})

test('an unreachable or refusing server never reads as a granted claim', async (t) => {
    const { server } = leaseServer({ apiKey: 'right' })
    const url = await listen(server)
    t.after(() => close(server))
    await assert.rejects(new RemoteWorkLease(url, { apiKey: 'wrong' }).claim('crm', 'c-1'), LeaseUnavailable)
    await assert.rejects(new RemoteWorkLease('http://127.0.0.1:9', { timeoutMs: 2000 }).claim('crm', 'c-1'), LeaseUnavailable)
    await assert.rejects(new RemoteWorkLease('http://127.0.0.1:9', { timeoutMs: 2000 }).status('crm', 'c-1'), LeaseUnavailable)

    const app = new FakeFormApp()
    const agent = formAgent()
    const dir = tempDir(t)
    const run = await autoCompile(agent, {
        workflowId: 'new-contact',
        cacheDir: dir,
        lease: new RemoteWorkLease('http://127.0.0.1:9', { timeoutMs: 2000 }),
    }).run(app.driver(), ADA)
    assert.equal(run.outcome, 'STOPPED')
    assert.match(run.reason, /work lease could not be reached/)
    assert.equal(agent.calls, 0)
    assert.equal(app.saveAttempts, 0)
    assert.equal(run.receipt.outcome, 'blocked')
})

test('OPENADAPT_LEASE_URL makes autoCompile share a remote lease: Run 1, Run 2, then a skip', async (t) => {
    const { server, rows, auth } = leaseServer({ apiKey: 'team-key' })
    const url = await listen(server)
    t.after(() => close(server))
    process.env.OPENADAPT_LEASE_URL = url
    process.env.OPENADAPT_API_KEY = 'team-key'
    t.after(() => {
        delete process.env.OPENADAPT_LEASE_URL
        delete process.env.OPENADAPT_API_KEY
    })
    const keys = generateSigningKey()
    const app = new FakeFormApp()
    const agent = formAgent()
    const compiler = autoCompile(agent, { workflowId: 'new-contact', app: 'crm', cacheDir: tempDir(t), signingKey: keys.privateKeyPem, settle: FAST })

    const run1 = await compiler.run(app.driver(), ADA)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    const run2 = await compiler.run(app.driver(), GRACE)
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.equal(run2.agentCalls, 0)
    const again = await compiler.run(app.driver(), GRACE)
    assert.equal(again.outcome, 'DUPLICATE_SKIPPED')
    assert.equal(app.saves.length, 2)
    assert.equal(rows.get('crm\nc-1001')?.state, 'COMMITTED')
    assert.equal(rows.get('crm\nc-1002')?.state, 'COMMITTED')
    assert.ok(auth.length > 0 && auth.every((a) => a === 'Bearer team-key'))
})
