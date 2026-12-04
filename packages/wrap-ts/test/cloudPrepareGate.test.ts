import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { test } from 'node:test'

import { autoCompile, cloudPrepareGate, zeroPhiPrepareCard, type StagedCard } from '../src/index.js'
import { FakeFormApp, close, formAgent, listen, readJson, sendJson, tempDir } from './helpers.js'

const ROWAN = { name: 'Rowan Vale', email: 'rowan@example.com', contact_id: 'C-1001' }
const FAST = { initialDelayMs: 0, maxPolls: 2, budgetMs: 1000 }

/**
 * A sign-off queue: answers each status poll from `answers` in turn (the last
 * one repeats). An `approved` answer with no `resolution` gets the one the
 * cloud store returns for an unchanged approval: the staged bindings, merged.
 */
function prepareServer(answers: (cardId: string) => unknown[], options: { failEnqueue?: number } = {}) {
    const bodies: string[] = []
    const auth: string[] = []
    let polls = 0
    let cardId = ''
    let enqueuedCard: Record<string, unknown> | null = null
    const server = createServer(async (req, res) => {
        auth.push(String(req.headers.authorization ?? ''))
        const url = new URL(req.url ?? '/', 'http://x')
        if (url.pathname !== '/api/prepare') return sendJson(res, 404, {})
        if (req.method === 'POST') {
            const body = (await readJson(req)) as { type: string; card: Record<string, unknown> }
            bodies.push(JSON.stringify(body))
            if (options.failEnqueue) return sendJson(res, options.failEnqueue, { error: 'down' })
            cardId = String(body.card.card_id ?? '')
            enqueuedCard = body.card
            return sendJson(res, 200, { accepted: true, card: body.card })
        }
        const list = answers(url.searchParams.get('card_id') ?? '')
        let answer = list[Math.min(polls, list.length - 1)] as Record<string, unknown>
        if (answer?.status === 'approved' && !('resolution' in answer) && enqueuedCard) {
            answer = {
                ...answer,
                card: enqueuedCard,
                resolution: {
                    card_id: enqueuedCard.card_id,
                    portal_origin: enqueuedCard.portal_origin,
                    commit_mode: enqueuedCard.commit_mode,
                    action: 'approve',
                    merged_bindings: enqueuedCard.staged_bindings,
                    resolution: {
                        card_id: enqueuedCard.card_id,
                        operator_id: 'op_test',
                        resolved_at_utc: '2026-12-04T00:00:00Z',
                        slot_bindings: {},
                        approve_all: true,
                    },
                },
            }
        }
        polls += 1
        return sendJson(res, 200, answer)
    })
    return { server, bodies, auth, polls: () => polls, cardId: () => cardId }
}

const fastClock = () => {
    let now = 0
    return { now: () => now, sleep: async (ms: number) => void (now += ms) }
}

test('approved after two pending polls; the card carries no typed value', async (t) => {
    const q = prepareServer((id) => [
        { card_id: id, status: 'pending' },
        { card_id: id, status: 'pending' },
        { card_id: id, status: 'approved' },
    ])
    const url = await listen(q.server)
    t.after(() => close(q.server))
    const gate = cloudPrepareGate(url, {
        apiKey: 'sk-1',
        pollMs: 1,
        paramNames: ['name', 'email', 'contact_id'],
        portalOrigin: 'http://app.test/contacts/new',
        ...fastClock(),
    })
    const app = new FakeFormApp()
    const run = await autoCompile(formAgent(), {
        workflowId: 'new-contact',
        cacheDir: tempDir(t),
        onBeforeCommit: gate,
        settle: FAST,
    }).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'VERIFIED', run.reason)
    assert.equal(q.polls(), 3)
    assert.equal(gate.lastStatus, 'approved')
    assert.equal(gate.lastCardId, q.cardId())
    assert.ok(q.auth.every((a) => a === 'Bearer sk-1'))

    const sent = q.bodies[0] as string
    for (const value of ['Rowan', 'Vale', 'rowan@example.com', 'C-1001', 'c-1001']) {
        assert.ok(!sent.toLowerCase().includes(value.toLowerCase()), `${value} was sent`)
    }
    const card = JSON.parse(sent).card
    assert.deepEqual(card.staged_bindings, { 0: '$name', 1: '$email', 2: '$contact_id' })
    assert.equal(card.portal_origin, 'http://app.test')
    assert.equal(card.redacted_preview, true)
})

test('rejected means no save', async (t) => {
    const q = prepareServer((id) => [{ card_id: id, status: 'rejected' }])
    const url = await listen(q.server)
    t.after(() => close(q.server))
    const app = new FakeFormApp()
    const run = await autoCompile(formAgent(), {
        workflowId: 'new-contact',
        cacheDir: tempDir(t),
        onBeforeCommit: cloudPrepareGate(url, { pollMs: 1 }),
    }).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(run.submits, 0)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(app.saveAttempts, 0)
})

test('pending past the timeout, an unreachable queue, a refused enqueue, or another card id all return false', async (t) => {
    const card: StagedCard = {
        workflowId: 'new-contact',
        app: 'crm',
        itemKey: 'c-1001',
        commitTarget: '#save',
        fields: { '#name': 'Rowan Vale' },
        bindings: { '#name': 'name' },
        params: { name: 'Rowan Vale', contact_id: 'C-1001' },
        steps: [],
    }

    const pending = prepareServer((id) => [{ card_id: id, status: 'pending' }])
    const url = await listen(pending.server)
    t.after(() => close(pending.server))
    const gate = cloudPrepareGate(url, { timeoutMs: 10_000, pollMs: 2_000, ...fastClock() })
    assert.equal(await gate(card), false)
    assert.equal(gate.lastStatus, 'timed out while pending')
    // Polls at 0, 2, 4, 6 and 8 s; at 10 s the deadline has passed, so no sixth poll is sent.
    assert.equal(pending.polls(), 5)

    const unreachable = cloudPrepareGate('http://127.0.0.1:9', { requestTimeoutMs: 2000 })
    assert.equal(await unreachable(card), false)
    assert.match(unreachable.lastStatus, /^not queued/)

    const refused = prepareServer(() => [], { failEnqueue: 503 })
    const refusedUrl = await listen(refused.server)
    t.after(() => close(refused.server))
    const refusedGate = cloudPrepareGate(refusedUrl)
    assert.equal(await refusedGate(card), false)
    assert.match(refusedGate.lastStatus, /HTTP 503/)

    const other = prepareServer(() => [{ card_id: 'ac_someone_else', status: 'approved' }])
    const otherUrl = await listen(other.server)
    t.after(() => close(other.server))
    const otherGate = cloudPrepareGate(otherUrl)
    assert.equal(await otherGate(card), false)
    assert.match(otherGate.lastStatus, /another card/)
})

test('zeroPhiPrepareCard sends generated slots for selectors and drops a workflow id that holds a value', () => {
    const card = zeroPhiPrepareCard(
        {
            workflowId: 'update-C-1001',
            app: 'crm',
            itemKey: 'c-1001',
            commitTarget: '#save',
            fields: { "input[value='Rowan Vale']": 'Rowan Vale', '#note': 'typed by hand', '#copy': 'twin' },
            bindings: { "input[value='Rowan Vale']": 'name', '#note': null, '#copy': null },
            params: { name: 'Rowan Vale', contact_id: 'C-1001', a: 'twin', b: 'twin' },
            steps: [{ op: 'goto', target: 'https://crm.example.com/c/C-1001/edit', value: null, param: null, check: false }],
        },
        'ac_fixed',
        { paramNames: ['name', 'contact_id'], portalOrigin: 'https://crm.example.com' },
    )
    assert.equal(card.card_id, 'ac_fixed')
    assert.deepEqual(card.staged_bindings, { 0: '$name', 1: '(not sent)', 2: '(not sent)' })
    assert.deepEqual(card.control_labels, { 0: 'field_1', 1: 'field_2', 2: 'field_3' })
    assert.deepEqual(card.control_selectors, { 0: 'field_1', 1: 'field_2', 2: 'field_3' })
    assert.equal(card.portal_origin, 'https://crm.example.com')
    assert.equal(card.workflow_summary, 'workflow: 3 field(s) staged')
    assert.ok(!JSON.stringify(card).includes('C-1001'))
})
