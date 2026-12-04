import assert from 'node:assert/strict'
import { createHmac } from 'node:crypto'
import { test } from 'node:test'

import {
    LeaseConfigError,
    LeaseUnavailable,
    RemoteWorkLease,
    autoCompile,
    generateSigningKey,
    isGranted,
    leaseItemDigest,
    recordFromWire,
} from '../src/index.js'
import { CONTRACT, FORM_TARGETS, FakeFormApp, close, formAgent, leaseServer, listen, tempDir } from './helpers.js'

const ROWAN = { name: 'Rowan Vale', email: 'rowan@example.com', contact_id: 'C-1001' }
const SASHA = { name: 'Sasha Kerr', email: 'sasha@example.com', contact_id: 'C-1002' }
const FAST = { initialDelayMs: 0, maxPolls: 2, budgetMs: 1000 }
const HMAC_KEY = 'test-lease-hmac-key-0123456789'

function digest(itemKey: string): string {
    return createHmac('sha256', Buffer.from(HMAC_KEY, 'utf8')).update(itemKey, 'utf8').digest('hex')
}

function remote(url: string, extra: ConstructorParameters<typeof RemoteWorkLease>[1] = {}): RemoteWorkLease {
    return new RemoteWorkLease(url, { hmacKey: HMAC_KEY, ...extra })
}

test('ten workers claim one item over HTTP: exactly one is granted, with the bearer key sent', async (t) => {
    const { server, auth } = leaseServer({ apiKey: 'k-123' })
    const url = await listen(server)
    t.after(() => close(server))
    const claims = await Promise.all(
        Array.from({ length: 10 }, (_, i) => remote(url, { apiKey: 'k-123', workerId: `w${i}` }).claim('crm', 'c-1')),
    )
    assert.equal(claims.filter(isGranted).length, 1)
    assert.ok(claims.filter((c) => !isGranted(c)).every((c) => c.decision === 'WAIT' && c.record?.state === 'PENDING'))
    assert.ok(auth.every((a) => a === 'Bearer k-123'))
})

test('fenced calls: commit by a stale claim is refused; status reads the row with ISO times', async (t) => {
    const { server } = leaseServer()
    const url = await listen(server)
    t.after(() => close(server))
    // 50 ms is below the server's 1 s floor, so the lease sends ttl_s = 1.
    const a = remote(url, { workerId: 'a', ttlMs: 50 })
    const b = remote(url, { workerId: 'b', ttlMs: 60_000 })
    const old = await a.claim('crm', 'c-1')
    assert.ok(old.expiresAt - Date.now() > 500, 'the TTL was raised to the server minimum')
    await new Promise((r) => setTimeout(r, 1100))
    const taken = await b.claim('crm', 'c-1')
    assert.equal(taken.decision, 'TAKEOVER')
    assert.equal(await a.commit(old), false)
    assert.equal(await b.markUncertain(taken, 'submit_in_flight'), true)
    assert.equal(await b.release(taken), false, 'release refused while uncertain')
    assert.equal(await b.commit(taken, 'save_verified'), true)
    const row = await a.status('crm', 'c-1')
    assert.equal(row?.state, 'COMMITTED')
    assert.equal(row?.holder, 'b')
    assert.equal(row?.fence, 2)
    assert.equal(row?.note, 'save_verified')
    assert.ok(Math.abs((row?.committedAt ?? 0) - Date.now()) < 5000, 'ISO times come back in milliseconds')
})

test('cloud lease wire contract: every request matches the server regexes, and no raw item key or free text is sent', async (t) => {
    const { server, seen, rejected, rows } = leaseServer()
    const url = await listen(server)
    t.after(() => close(server))
    const lease = remote(url, { ttlMs: 10 })
    const claim = await lease.claim('  CRM-Prod ', ROWAN.contact_id)
    assert.ok(isGranted(claim))
    await lease.heartbeat(claim, { ttlMs: 10_000_000 })
    // Free text in a note could carry a name: it goes out as a code.
    await lease.markUncertain(claim, `sent for ${ROWAN.name}`)
    await lease.commit(claim, 'save_verified')
    await lease.status('crm-prod', ROWAN.contact_id)
    assert.deepEqual(rejected, [], 'the server refused nothing')
    assert.deepEqual(
        seen.map((r) => r.verb),
        ['claim', 'heartbeat', 'uncertain', 'commit', 'status'],
    )
    for (const { verb, body } of seen) {
        assert.match(String(body.app), CONTRACT.app, verb)
        assert.equal(body.app, 'crm-prod', 'app is trimmed and lower-cased')
        assert.match(String(body.item_key), CONTRACT.itemKey, verb)
        assert.equal(body.item_key, digest('c-1001'), 'item_key is HMAC-SHA256 of the canonical key')
        if (body.note !== undefined) assert.match(String(body.note), CONTRACT.note, verb)
        if (body.ttl_s !== undefined) {
            assert.equal(typeof body.ttl_s, 'number')
            assert.ok((body.ttl_s as number) >= CONTRACT.ttl.min && (body.ttl_s as number) <= CONTRACT.ttl.max, `${verb} ttl_s ${body.ttl_s}`)
        }
        if (body.holder !== undefined) assert.match(String(body.holder), CONTRACT.holder, verb)
    }
    assert.equal(seen[2]?.body.note, 'redacted')
    assert.equal(seen[0]?.body.ttl_s, 1)
    assert.equal(seen[1]?.body.ttl_s, 3600)
    const wire = JSON.stringify(seen)
    for (const raw of ['C-1001', 'c-1001', 'Rowan', 'rowan']) assert.ok(!wire.includes(raw), `${raw} went over the wire`)
    assert.equal([...rows.keys()][0], `crm-prod\n${digest('c-1001')}`)
})

test('the item key digest folds case, width and spacing like canonical_item_key before the HMAC', () => {
    assert.equal(leaseItemDigest(HMAC_KEY, '  C-1001 '), digest('c-1001'))
    assert.equal(leaseItemDigest(HMAC_KEY, 'ＣＯ-1001'), digest('co-1001'))
    assert.equal(leaseItemDigest(HMAC_KEY, 'Straße'), digest('strasse'), 'ß folds to ss, as Python casefold does')
    assert.notEqual(leaseItemDigest('another-key-0123456789', 'c-1001'), digest('c-1001'))
    assert.throws(() => leaseItemDigest(HMAC_KEY, '   '), LeaseConfigError)
})

test('a remote lease with no HMAC key, or an app the server rejects, refuses before sending anything', async (t) => {
    const { server, seen } = leaseServer()
    const url = await listen(server)
    t.after(() => close(server))
    const saved = process.env.OPENADAPT_LEASE_HMAC_KEY
    delete process.env.OPENADAPT_LEASE_HMAC_KEY
    t.after(() => {
        if (saved !== undefined) process.env.OPENADAPT_LEASE_HMAC_KEY = saved
    })
    assert.throws(() => new RemoteWorkLease(url), (err: Error) => err instanceof LeaseConfigError && /OPENADAPT_LEASE_HMAC_KEY/.test(err.message))
    assert.throws(() => new RemoteWorkLease(url, { hmacKey: 'short' }), LeaseConfigError)
    process.env.OPENADAPT_LEASE_HMAC_KEY = HMAC_KEY
    assert.ok(new RemoteWorkLease(url), 'the key can come from OPENADAPT_LEASE_HMAC_KEY')
    await assert.rejects(remote(url).claim('my app!', 'c-1'), LeaseConfigError)
    await assert.rejects(remote(url).claim('-crm', 'c-1'), LeaseConfigError)
    assert.deepEqual(seen, [])

    // autoCompile with OPENADAPT_LEASE_URL but no key stops before the agent runs.
    delete process.env.OPENADAPT_LEASE_HMAC_KEY
    process.env.OPENADAPT_LEASE_URL = url
    t.after(() => delete process.env.OPENADAPT_LEASE_URL)
    const app = new FakeFormApp()
    const agent = formAgent()
    const run = await autoCompile(agent, { workflowId: 'new-contact', app: 'crm', cacheDir: tempDir(t) }).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED')
    assert.match(run.reason, /work lease is not set up: .*OPENADAPT_LEASE_HMAC_KEY/)
    assert.equal(agent.calls, 0)
    assert.equal(app.saveAttempts, 0)
    assert.deepEqual(seen, [])
})

test('wire times: ISO-8601 strings from the cloud lease API and epoch seconds both read; anything else does not', () => {
    const base = { app: 'crm', item_key: 'a'.repeat(64), holder: 'w', fence: 1, state: 'PENDING', uncertain: false, note: '' }
    const iso = recordFromWire({ ...base, claimed_at: '2026-12-04T15:00:00.000Z', expires_at: '2026-12-04T15:01:00.000Z', committed_at: null })
    assert.equal(iso?.claimedAt, Date.parse('2026-12-04T15:00:00.000Z'))
    assert.equal(iso?.expiresAt, Date.parse('2026-12-04T15:01:00.000Z'))
    assert.equal(iso?.committedAt, null)
    const secs = recordFromWire({ ...base, claimed_at: 1_800_000_000, expires_at: 1_800_000_060.5, committed_at: 1_800_000_030 })
    assert.equal(secs?.expiresAt, 1_800_000_060_500)
    assert.equal(secs?.committedAt, 1_800_000_030_000)
    assert.throws(() => recordFromWire({ ...base, claimed_at: 'yesterday', expires_at: 1 }), /ISO-8601/)
    assert.throws(() => recordFromWire({ ...base, state: 'MAYBE', claimed_at: 1, expires_at: 1 }), /unknown lease state/)
})

test('a claim answer with an ISO expires_at is read; a granted claim with no expiry is not', async () => {
    const answer = (body: unknown) =>
        (async () => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })) as typeof fetch
    const granted = {
        decision: 'GRANTED',
        granted: true,
        fence: 3,
        expires_at: '2026-12-04T15:00:00.000Z',
        previous_holder: '',
        record: null,
    }
    const claim = await remote('http://lease.test', { fetch: answer(granted) }).claim('crm', 'c-1')
    assert.equal(claim.expiresAt, Date.parse('2026-12-04T15:00:00.000Z'))
    assert.equal(claim.fence, 3)
    await assert.rejects(remote('http://lease.test', { fetch: answer({ ...granted, expires_at: null }) }).claim('crm', 'c-1'), LeaseUnavailable)
    await assert.rejects(remote('http://lease.test', { fetch: answer({ ...granted, granted: false }) }).claim('crm', 'c-1'), LeaseUnavailable)
    const waiting = await remote('http://lease.test', {
        fetch: answer({ decision: 'WAIT', granted: false, fence: 0, expires_at: null, previous_holder: '', record: null }),
    }).claim('crm', 'c-1')
    assert.equal(waiting.decision, 'WAIT')
})

test('an unreachable or refusing server never reads as a granted claim', async (t) => {
    const { server } = leaseServer({ apiKey: 'right' })
    const url = await listen(server)
    t.after(() => close(server))
    await assert.rejects(remote(url, { apiKey: 'wrong' }).claim('crm', 'c-1'), LeaseUnavailable)
    await assert.rejects(remote('http://127.0.0.1:9', { timeoutMs: 2000 }).claim('crm', 'c-1'), LeaseUnavailable)
    await assert.rejects(remote('http://127.0.0.1:9', { timeoutMs: 2000 }).status('crm', 'c-1'), LeaseUnavailable)

    const app = new FakeFormApp()
    const agent = formAgent()
    const dir = tempDir(t)
    const run = await autoCompile(agent, {
        workflowId: 'new-contact',
        cacheDir: dir,
        lease: remote('http://127.0.0.1:9', { timeoutMs: 2000 }),
    }).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED')
    assert.match(run.reason, /work lease could not be reached/)
    assert.equal(agent.calls, 0)
    assert.equal(app.saveAttempts, 0)
    assert.equal(run.receipt.outcome, 'blocked')
})

test('OPENADAPT_LEASE_URL makes autoCompile share a remote lease: Run 1, Run 2, then a skip', async (t) => {
    const { server, rows, auth, seen, rejected } = leaseServer({ apiKey: 'team-key' })
    const url = await listen(server)
    t.after(() => close(server))
    process.env.OPENADAPT_LEASE_URL = url
    process.env.OPENADAPT_API_KEY = 'team-key'
    process.env.OPENADAPT_LEASE_HMAC_KEY = HMAC_KEY
    t.after(() => {
        delete process.env.OPENADAPT_LEASE_URL
        delete process.env.OPENADAPT_API_KEY
        delete process.env.OPENADAPT_LEASE_HMAC_KEY
    })
    const keys = generateSigningKey()
    const app = new FakeFormApp()
    const agent = formAgent()
    const compiler = autoCompile(agent, {
        workflowId: 'new-contact',
        app: 'crm',
        cacheDir: tempDir(t),
        signingKey: keys.privateKeyPem,
        settle: FAST,
        reusableUrls: ['http://app.test/contacts/new'],
        reusableTargets: FORM_TARGETS,
    })

    const run1 = await compiler.run(app.driver(), ROWAN)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    const run2 = await compiler.run(app.driver(), SASHA)
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.equal(run2.agentCalls, 0)
    const again = await compiler.run(app.driver(), SASHA)
    assert.equal(again.outcome, 'DUPLICATE_SKIPPED')
    assert.equal(app.saves.length, 2)
    assert.equal(rows.get(`crm\n${digest('c-1001')}`)?.state, 'COMMITTED')
    assert.equal(rows.get(`crm\n${digest('c-1002')}`)?.state, 'COMMITTED')
    assert.equal(rows.get(`crm\n${digest('c-1002')}`)?.note, 'save_verified')
    assert.ok(auth.length > 0 && auth.every((a) => a === 'Bearer team-key'))
    assert.deepEqual(rejected, [], 'the server refused nothing autoCompile sent')
    const notes = seen.map((r) => r.body.note).filter((n) => n !== undefined)
    assert.ok(notes.length > 0 && notes.every((n) => CONTRACT.note.test(String(n))), JSON.stringify(notes))
    assert.ok(notes.includes('submit_in_flight') && notes.includes('save_verified'))
    // The receipt carries a digest of the key, never the key.
    for (const run of [run1, run2, again]) {
        const receipt = JSON.stringify(run.receipt)
        assert.ok(!/c-100[12]/i.test(receipt), 'raw item key in the receipt')
        assert.match(String(run.receipt.identity.item_key_sha256), /^[0-9a-f]{64}$/)
    }
})
