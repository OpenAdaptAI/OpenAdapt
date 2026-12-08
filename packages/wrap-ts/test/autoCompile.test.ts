import assert from 'node:assert/strict'
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { test } from 'node:test'

import {
    FileWorkLease,
    PROGRAM_SCHEMA,
    autoCompile,
    canonicalItemKey,
    canonicalJson,
    generateSigningKey,
    maskHtmlForRepair,
    parseProgram,
    sha256Hex,
    verifyReceipt,
    wrapPlaywrightPage,
    type AgentAction,
    type AutoCompileOptions,
    type DriftRepairRequest,
    type FunctionAgent,
    type StagedCard,
    type StepAgent,
} from '../src/index.js'
import { FORM_TARGETS, FakeFormApp, formAgent, tempDir } from './helpers.js'

const ROWAN = { name: 'Rowan Vale', email: 'rowan@example.com', contact_id: 'C-1001' }
const SASHA = { name: 'Sasha Kerr', email: 'sasha@example.com', contact_id: 'C-1002' }
const KEYS = generateSigningKey()
const FAST = { initialDelayMs: 0, maxPolls: 2, budgetMs: 1000 }

function options(cacheDir: string, extra: Partial<AutoCompileOptions> = {}): AutoCompileOptions {
    return {
        workflowId: 'new-contact',
        app: 'crm',
        cacheDir,
        signingKey: KEYS.privateKeyPem,
        settle: FAST,
        leaseWaitMs: 2000,
        leasePollMs: 10,
        reusableUrls: ['http://app.test/contacts/new'],
        reusableTargets: FORM_TARGETS,
        ...extra,
    }
}

test('Run 1 compiles the agent run; Run 2 replays it with 0 agent calls', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const agent = formAgent()
    const compiler = autoCompile(agent, options(dir))

    const run1 = await compiler.run(app.driver(), ROWAN)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    assert.equal(run1.mode, 'cold')
    assert.equal(run1.compiled, true)
    assert.equal(run1.agentCalls, 1)
    assert.equal(run1.submits, 1)
    assert.equal(run1.itemKey, 'c-1001')
    assert.equal(run1.receipt.outcome, 'confirmed')
    assert.equal(run1.receipt.checked_how, 'reopened')
    assert.ok(verifyReceipt(run1.receipt, KEYS.publicKeyPem))

    const program = parseProgram(JSON.parse(readFileSync(run1.programPath as string, 'utf8')))
    assert.deepEqual(program.params, ['contact_id', 'email', 'name'])
    assert.deepEqual(program.item_key_fields, ['contact_id'])
    assert.deepEqual(
        program.steps.map((s) => [s.op, s.target, s.param]),
        [
            ['goto', 'http://app.test/contacts/new', null],
            ['fill', '#name', 'name'],
            ['fill', '#email', 'email'],
            ['fill', '#contact-id', 'contact_id'],
        ],
    )
    assert.equal(program.commit_target, '#save')
    // "required" was on the form before the save, so it isn't taken as an error.
    assert.ok(!program.error_markers.includes('required'))
    assert.ok(program.error_markers.includes('error'))
    // No typed value is stored in the program.
    assert.ok(!readFileSync(run1.programPath as string, 'utf8').includes('Rowan'))

    const run2 = await compiler.run(app.driver(), SASHA)
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.equal(run2.mode, 'warm')
    assert.equal(run2.agentCalls, 0)
    assert.equal(agent.calls, 1, 'the agent was not called on Run 2')
    assert.equal(run2.submits, 1)
    assert.equal(run2.programSha256, program.sha256)
    assert.equal(run2.receipt.identity.agent_calls, 0)
    assert.equal(run2.receipt.contract_receipt_sha256, program.sha256)
    assert.ok(verifyReceipt(run2.receipt, KEYS.publicKeyPem))
    assert.deepEqual(app.saves, [
        { name: 'Rowan Vale', email: 'rowan@example.com', id: 'C-1001' },
        { name: 'Sasha Kerr', email: 'sasha@example.com', id: 'C-1002' },
    ])
})

test('a step agent counts one call per action, and Run 2 makes none', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    let acts = 0
    const agent: StepAgent = {
        act(observation, task) {
            acts += 1
            const p = task.params
            const plan: AgentAction[] = [
                { type: 'goto', url: 'http://app.test/contacts/new' },
                { type: 'fill', target: '#name', value: String(p.name) },
                { type: 'fill', target: '#email', value: String(p.email) },
                { type: 'fill', target: '#contact-id', value: String(p.contact_id) },
                { type: 'click', target: '#save', commit: true },
                { type: 'done' },
            ]
            return plan[observation.step] as AgentAction
        },
    }
    const compiler = autoCompile(agent, options(dir))
    const run1 = await compiler.run(app.driver(), ROWAN)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    assert.equal(run1.agentCalls, 6)
    const run2 = await compiler.run(app.driver(), SASHA)
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.equal(run2.agentCalls, 0)
    assert.equal(acts, 6)
})

test('the same record a second time is skipped without touching the form', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    const driver = app.driver()
    const again = await compiler.run(driver, { ...ROWAN, name: 'rowan  VALE' })
    assert.equal(again.outcome, 'DUPLICATE_SKIPPED', again.reason)
    assert.equal(again.submits, 0)
    assert.deepEqual(driver.attempts, [])
    assert.equal(again.receipt.outcome, 'blocked')
    assert.equal(app.saves.length, 1)
})

test('concurrent workers save one record exactly once, warm and cold', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.saveDelayMs = 40

    // Cold: no program yet, five workers race Run 1 for the same contact.
    const coldAgents = Array.from({ length: 5 }, () => formAgent())
    const cold = await Promise.all(coldAgents.map((a) => autoCompile(a, options(dir)).run(app.driver(), ROWAN)))
    assert.deepEqual(cold.map((r) => r.outcome).sort(), ['DUPLICATE_SKIPPED', 'DUPLICATE_SKIPPED', 'DUPLICATE_SKIPPED', 'DUPLICATE_SKIPPED', 'VERIFIED'])
    assert.equal(app.savesFor('C-1001'), 1)
    assert.equal(coldAgents.reduce((n, a) => n + a.calls, 0), 1, 'only the winner called its agent')

    // Warm: eight workers replay the program for one new contact at once.
    const warm = await Promise.all(
        Array.from({ length: 8 }, () => autoCompile(formAgent(), options(dir)).run(app.driver(), SASHA)),
    )
    const verified = warm.filter((r) => r.outcome === 'VERIFIED')
    assert.equal(verified.length, 1, warm.map((r) => `${r.outcome}: ${r.reason}`).join('\n'))
    assert.equal(warm.filter((r) => r.outcome === 'DUPLICATE_SKIPPED').length, 7)
    assert.ok(warm.every((r) => r.agentCalls === 0))
    assert.equal(app.savesFor('C-1002'), 1)
    assert.equal(app.saveClicks, 2)
})

test('UI drift on a field stops before the save; nothing is sent', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')

    app.selectors.email = '#email-address'
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(run.outcome, 'STOPPED')
    assert.match(run.reason, /step 2 \(fill #email\) failed: TimeoutError/)
    assert.equal(run.submits, 0)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(run.receipt.dispatched, false)
    assert.equal(app.saves.length, 1)
    const lease = new FileWorkLease(join(dir, 'lease'))
    assert.equal((await lease.status('crm', 'c-1002'))?.state, 'RELEASED')
})

test('UI drift on the save button stops as UNCERTAIN and holds the record', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir, { leaseWaitMs: 50 }))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')

    app.selectors.save = '#save-contact'
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(run.receipt.outcome, 'uncertain')
    assert.equal(run.receipt.checked_how, 'unchecked')
    assert.equal(run.receipt.dispatched, true)
    assert.equal(run.settle?.outcome, 'COMPLETED_UNVERIFIED')
    assert.equal(run.settle?.submitStatus, 'UNKNOWN')
    assert.ok(verifyReceipt(run.receipt, KEYS.publicKeyPem))

    const lease = new FileWorkLease(join(dir, 'lease'))
    const row = await lease.status('crm', 'c-1002')
    assert.equal(row?.state, 'PENDING')
    assert.equal(row?.uncertain, true)

    // A retry stops without clicking Save again, even with the app fixed.
    app.selectors.save = '#save'
    const attemptsBefore = app.saveAttempts
    const retry = await compiler.run(app.driver(), SASHA)
    assert.equal(retry.outcome, 'STOPPED')
    assert.match(retry.reason, /HELD_UNCERTAIN/)
    assert.equal(app.saveAttempts, attemptsBefore)

    // A person checks the record, finds it absent, and releases it.
    assert.equal(await lease.resolve('crm', 'c-1002', false, 'checked: not saved'), true)
    const after = await compiler.run(app.driver(), SASHA)
    assert.equal(after.outcome, 'VERIFIED', after.reason)
    assert.equal(app.savesFor('C-1002'), 1)
})

test('a save whose screen does not show the values is REFUTED', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    app.savedPage = () => 'Contact saved.'
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(run.receipt.outcome, 'refuted')
    assert.equal(run.receipt.checked_how, 'reopened')
    assert.match(run.reason, /post_save_screen:#name not shown/)
})

test('error text after the save stops the run', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.savedPage = (r) => `Could not save ${r.name} ${r.email} ${r.id}: try again`
    const run = await autoCompile(formAgent(), options(dir)).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(run.compiled, false)
    assert.match(run.reason, /error text could not, try again/)
})

test('onBeforeCommit sees the staged card and can refuse the save', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const cards: StagedCard[] = []
    const compiler = autoCompile(
        formAgent(),
        options(dir, {
            onBeforeCommit: (card) => {
                cards.push(card)
                return false
            },
        }),
    )
    const run = await compiler.run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED')
    assert.match(run.reason, /refused/)
    assert.equal(run.submits, 0)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(run.compiled, false)
    assert.equal(app.saveAttempts, 0)
    assert.equal(await compiler.loadProgram(), null)
    assert.equal(cards.length, 1)
    assert.deepEqual(cards[0]?.fields, { '#name': 'Rowan Vale', '#email': 'rowan@example.com', '#contact-id': 'C-1001' })
    assert.equal(cards[0]?.commitTarget, '#save')
    assert.equal(cards[0]?.itemKey, 'c-1001')
    const lease = new FileWorkLease(join(dir, 'lease'))
    assert.equal((await lease.status('crm', 'c-1001'))?.state, 'RELEASED')

    // A hook that answers anything but true, or throws, also refuses.
    for (const hook of [async () => 'yes' as unknown as boolean, () => { throw new Error('queue down') }]) {
        const r = await autoCompile(formAgent(), options(dir, { onBeforeCommit: hook })).run(app.driver(), ROWAN)
        assert.equal(r.outcome, 'STOPPED')
        assert.equal(app.saveAttempts, 0)
    }
    const ok = await autoCompile(formAgent(), options(dir, { onBeforeCommit: async () => true })).run(app.driver(), ROWAN)
    assert.equal(ok.outcome, 'VERIFIED', ok.reason)
})

test('a changed program file stops the run', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir))
    const run1 = await compiler.run(app.driver(), ROWAN)
    const raw = JSON.parse(readFileSync(run1.programPath as string, 'utf8'))
    raw.commit_target = '#delete'
    writeFileSync(run1.programPath as string, JSON.stringify(raw))
    const run2 = await compiler.run(app.driver(), SASHA)
    assert.equal(run2.outcome, 'STOPPED')
    assert.match(run2.reason, /changed after it was compiled/)
    assert.equal(app.saves.length, 1)
})

test('params that do not match the program stop the run', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir))
    await compiler.run(app.driver(), ROWAN)
    const run = await compiler.run(app.driver(), { name: 'x', contact_id: 'C-9' })
    assert.equal(run.outcome, 'STOPPED')
    assert.match(run.reason, /don't match/)
})

test('a version 1 program and a Python program are refused; a version 2 program keeps its digest', () => {
    // Written before repaired steps were marked: a repaired selector in it would look like Run 1's.
    const v1 = JSON.parse(readFileSync(new URL('../../test/fixtures/v1-program.json', import.meta.url), 'utf8'))
    assert.equal(v1.schema, 'openadapt.auto_compile.program/v1')
    assert.throws(() => parseProgram(v1), /not an auto-compile program/)
    // Python's openadapt.auto_compile writes its own program format (v3 at the time of writing).
    assert.throws(() => parseProgram({ ...v1, schema: 'openadapt.auto_compile.program/v3' }), /not an auto-compile program/)

    assert.equal(PROGRAM_SCHEMA, 'openadapt.wrap_ts.program/v2')
    const { sha256: _old, ...rest } = v1
    const body = { ...rest, schema: PROGRAM_SCHEMA }
    const raw = { ...body, sha256: sha256Hex(canonicalJson(body)) }
    const program = parseProgram(raw)
    assert.equal(program.sha256, raw.sha256)
    assert.equal(program.steps[2]?.value, 'café ✓')
    assert.throws(() => parseProgram({ ...raw, commit_target: '#other' }), /changed after it was compiled/)
})

test('item keys fold case and spacing for ASCII IDs', () => {
    assert.equal(canonicalItemKey('  C-1001 ', null, 'ROWAN  Vale'), 'c-1001|rowan vale')
})

test('wrapPlaywrightPage passes a short timeout and reads the body text', async () => {
    const calls: unknown[][] = []
    const page = {
        goto: async (url: string) => calls.push(['goto', url]),
        fill: async (s: string, v: string, o?: { timeout?: number }) => calls.push(['fill', s, v, o?.timeout]),
        click: async (s: string, o?: { timeout?: number }) => calls.push(['click', s, o?.timeout]),
        innerText: async (s: string) => {
            calls.push(['innerText', s])
            return 'hello'
        },
    }
    const driver = wrapPlaywrightPage(page, { timeoutMs: 1234 })
    await driver.goto?.('http://x')
    await driver.fill('#a', 'b')
    await driver.click('#c')
    assert.equal(await driver.screenText(), 'hello')
    assert.deepEqual(calls, [
        ['goto', 'http://x'],
        ['fill', '#a', 'b', 1234],
        ['click', '#c', 1234],
        ['innerText', 'body'],
    ])
})

// -- ungated saves -------------------------------------------------------------

test('a plain click on Save, never through submit, is refused before it reaches the page', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const cards: StagedCard[] = []
    const agent: FunctionAgent = async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.click('#save')
    }
    const compiler = autoCompile(agent, options(dir, { leaseWaitMs: 50, onBeforeCommit: (c) => (cards.push(c), true) }))
    const run = await compiler.run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(run.compiled, false)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(run.receipt.dispatched, false)
    assert.match(run.reason, /might save outside the gate/)
    assert.equal(app.saveAttempts, 0, 'the click was never sent')
    assert.equal(cards.length, 0)
    const row = await new FileWorkLease(join(dir, 'lease')).status('crm', 'c-1001')
    assert.equal(row?.state, 'RELEASED')
})

test('a step agent click on Save without commit is refused too', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const plan: AgentAction[] = [
        { type: 'goto', url: 'http://app.test/contacts/new' },
        { type: 'fill', target: '#name', value: ROWAN.name },
        { type: 'fill', target: '#email', value: ROWAN.email },
        { type: 'fill', target: '#contact-id', value: ROWAN.contact_id },
        { type: 'click', target: '#save' },
        { type: 'done' },
    ]
    const agent: StepAgent = { act: (o) => plan[o.step] as AgentAction }
    const run = await autoCompile(agent, options(dir)).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(app.saveAttempts, 0)
})

test('with commitTargets, a click on Save goes through the gate and is compiled once', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const cards: StagedCard[] = []
    const agent: FunctionAgent = async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.click('#save')
    }
    const compiler = autoCompile(agent, options(dir, { commitTargets: ['#save'], onBeforeCommit: (c) => (cards.push(c), true) }))
    const run1 = await compiler.run(app.driver(), ROWAN)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    assert.equal(run1.compiled, true)
    assert.equal(cards.length, 1)
    assert.equal(cards[0]?.commitTarget, '#save')
    const program = parseProgram(JSON.parse(readFileSync(run1.programPath as string, 'utf8')))
    assert.ok(!program.steps.some((s) => s.target === '#save'), 'the save is not also a step')

    const run2 = await compiler.run(app.driver(), SASHA)
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.equal(app.saveClicks, 2, 'one click per record')

    // A refused card means the click is never sent.
    const refuse = autoCompile(agent, options(tempDir(t), { commitTargets: ['#save'], onBeforeCommit: () => false }))
    const refused = await refuse.run(app.driver(), { ...ROWAN, contact_id: 'C-9' })
    assert.equal(refused.outcome, 'STOPPED')
    assert.equal(refused.receipt.outcome, 'blocked')
    assert.equal(app.savesFor('C-9'), 0)
})

test('a safe click on a control and then submit on it: the submit is refused', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    let hookCalls = 0
    const agent: FunctionAgent = async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.click('#details-tab')
        await d.submit('#details-tab')
    }
    const run = await autoCompile(agent, options(dir, { safeClickTargets: ['#details-tab'], onBeforeCommit: () => (hookCalls++, true) })).run(
        app.driver(),
        ROWAN,
    )
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(hookCalls, 0)
    assert.equal(app.tabClicks, 1)
    assert.match(run.reason, /already clicked as a control that never saves/)
    assert.equal(run.receipt.outcome, 'blocked')
})

test('after the save, the recording driver refuses more steps and the run is not compiled', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const agent: FunctionAgent = async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
        await d.click('#save')
    }
    const run = await autoCompile(agent, options(dir)).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'VERIFIED', run.reason)
    assert.equal(run.compiled, false)
    assert.match(run.reason, /not compiled: the agent acted after the save/)
    assert.equal(app.saveClicks, 1)
})

test('a program that clicks the save control as a step is refused', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const run1 = await autoCompile(formAgent(), options(dir)).run(app.driver(), ROWAN)
    const raw = JSON.parse(readFileSync(run1.programPath as string, 'utf8'))
    raw.steps.push({ op: 'click', target: '#save', value: null, param: null, check: false })
    assert.throws(() => parseProgram(raw), /changed after it was compiled/)
})

// -- the reopened record -------------------------------------------------------

test('the banner shows the typed values but the reopened record dropped one: STOPPED, held uncertain, not compiled', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.dropField = 'email'
    const compiler = autoCompile(formAgent(), options(dir, { leaseWaitMs: 50 }))
    const run = await compiler.run(app.driver(), ROWAN)
    // The same-screen read alone would have passed.
    assert.match(app.savedPage({ name: ROWAN.name, email: ROWAN.email, id: ROWAN.contact_id }), /rowan@example\.com/)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.notEqual(run.outcome, 'VERIFIED')
    assert.equal(run.compiled, false)
    assert.equal(run.programPath, null)
    assert.equal(await compiler.loadProgram(), null)
    assert.match(run.reason, /reopened:#email holds a different value/)
    assert.equal(run.receipt.outcome, 'refuted')
    assert.equal(run.receipt.checked_how, 'reopened')
    const row = await new FileWorkLease(join(dir, 'lease')).status('crm', 'c-1001')
    assert.equal(row?.state, 'PENDING')
    assert.equal(row?.uncertain, true)
    assert.equal(app.savesFor('C-1001'), 1)
    // A retry does not save it again.
    assert.match((await compiler.run(app.driver(), ROWAN)).reason, /HELD_UNCERTAIN/)
    assert.equal(app.savesFor('C-1001'), 1)
})

test('with reopenText, a good save is VERIFIED as reopened and Run 2 checks the reopened record too', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir))
    const run1 = await compiler.run(app.driver(), ROWAN)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    assert.equal(run1.receipt.checked_how, 'reopened')
    assert.equal((await compiler.loadProgram())?.check_reopened, true)
    const noReopen = await compiler.run(app.driver({ reopen: false }), SASHA)
    assert.equal(noReopen.outcome, 'STOPPED')
    assert.match(noReopen.reason, /can't reopen/)
    assert.equal(app.savesFor('C-1002'), 0)
    app.dropField = 'name'
    const run2 = await compiler.run(app.driver(), SASHA)
    assert.equal(run2.outcome, 'STOPPED', run2.reason)
    assert.equal(run2.receipt.outcome, 'refuted')
})

test('by default a driver that cannot reopen stops before anything is typed', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const agent = formAgent()
    const compiler = autoCompile(agent, options(dir))
    const driver = app.driver({ reopen: false })
    const run = await compiler.run(driver, ROWAN)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.match(run.reason, /requireReopen: false/)
    assert.equal(agent.calls, 0)
    assert.equal(run.submits, 0)
    assert.deepEqual(driver.attempts, [])
    assert.equal(app.saveAttempts, 0)
    assert.equal(run.compiled, false)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(run.receipt.dispatched, false)
    assert.equal(await new FileWorkLease(join(dir, 'lease')).status('crm', 'c-1001'), null)
})

test('requireReopen: false checks the post-save screen only and the receipt says same_screen', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir, { requireReopen: false }))
    const run1 = await compiler.run(app.driver({ reopen: false }), ROWAN)
    const run2 = await compiler.run(app.driver({ reopen: false }), SASHA)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.equal(run2.agentCalls, 0)
    assert.equal(run1.receipt.checked_how, 'same_screen')
    assert.equal(run2.receipt.checked_how, 'same_screen')
    assert.ok(verifyReceipt(run2.receipt, KEYS.publicKeyPem))
    assert.equal((await compiler.loadProgram())?.check_reopened, false)
    // A compiler on the default asks for the reopened record even though the program does not.
    const strict = await autoCompile(formAgent(), options(dir)).run(app.driver({ reopen: false }), { ...SASHA, contact_id: 'C-1003' })
    assert.equal(strict.outcome, 'STOPPED')
    assert.match(strict.reason, /can't reopen/)
    assert.equal(app.savesFor('C-1003'), 0)
})

// -- drift repair --------------------------------------------------------------

const RAW_WORDS = [ROWAN, SASHA].flatMap((p) => Object.values(p)).flatMap((v) => v.split(/[^\p{L}\p{N}]+/u)).filter((w) => w.length >= 3)

function assertNoRawValues(text: string): void {
    // Placeholders are random hex, so one can contain digits like 1002 by chance.
    const bare = text.replace(/SYM_[0-9A-F]{8}/g, 'SYM').toLowerCase()
    for (const word of RAW_WORDS) assert.ok(!bare.includes(word.toLowerCase()), `masked text contains ${word}`)
}

test('maskHtmlForRepair keeps structure and form words, hides every value, and unmasks its own placeholders', () => {
    const html =
        '<!-- Rowan --><style>.x{content:"Rowan"}</style><form class="patient Rowan"><label>Name<input id="name" value="Rowan Vale"></label>' +
        "<p data-x='Sasha Kerr'>Sasha Kerr, C-1002</p><button type=submit>Save</button><button>Save Note</button></form>"
    const masked = maskHtmlForRepair(html, ['Rowan Vale', 'save note'], { staticLabels: ['Name', 'Save'], staticSelectors: ['#name'] })
    assertNoRawValues(masked.html)
    assert.match(masked.html, /^<form class="SYM_[0-9A-F]{8} SYM_[0-9A-F]{8}"><label>Name<input id="name" value="SYM_/)
    assert.match(masked.html, /<button type=submit>SYM_[0-9A-F]{8}<\/button>/, 'a form word inside a value is hidden too')
    assert.equal(masked.unmask(masked.html), html.replace(/<!--.*?-->|<style>.*?<\/style>/g, ''))
    // A custom attribute name is masked like text: only standard names stay readable.
    // A data-bearing value is replaced whole, by one placeholder.
    const sym = /data-SYM_[0-9A-F]{8}='(SYM_[0-9A-F]{8})'/.exec(masked.html)?.[1] as string
    assert.equal(masked.unmask(`p[data-x="${sym}"]`), 'p[data-x="Sasha Kerr"]')
    assert.notEqual(maskHtmlForRepair(html).html.match(/SYM_\w+/)?.[0], maskHtmlForRepair(html).html.match(/SYM_\w+/)?.[0], 'a fresh key per mask')
})

/** The form's labels, and the moved email field declared as a control that is the same for every record. */
const REPAIRABLE = {
    repairLabels: ['Name', 'Email', 'Contact ID', 'Save'],
    repairParamNames: ['name', 'email', 'contact_id'],
    reusableTargets: [...FORM_TARGETS, '#email-address'],
}

/** A structural repair agent: finds the input under the label that names the failed field, from the masked page only. */
function labelRepair(seen: DriftRepairRequest[]) {
    return (req: DriftRepairRequest): string | null => {
        seen.push(req)
        const label = { name: 'Name', email: 'Email', contact_id: 'Contact ID' }[req.param as string]
        const id = new RegExp(`<label>${label}<input id="([^"]+)"`).exec(req.maskedHtml)?.[1]
        return id ? `#${id}` : null
    }
}

test('onDriftRepair sees a masked page, and its selector is saved only after a VERIFIED save', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    // An API read keyed by parameter: the repaired field is checked under its parameter, not its new selector.
    app.reopenKeys = 'params'
    const seen: DriftRepairRequest[] = []
    const compiler = autoCompile(formAgent(), options(dir, { onDriftRepair: labelRepair(seen), ...REPAIRABLE }))
    const run1 = await compiler.run(app.driver(), ROWAN)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    const before = await compiler.loadProgram()

    app.selectors.email = '#email-address'
    const run2 = await compiler.run(app.driver(), SASHA)
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.equal(run2.agentCalls, 0)
    assert.deepEqual(run2.repaired, [{ stepIndex: 2, from: '#email', to: '#email-address' }])
    assert.match(run2.reason, /repaired step 2 and saved the program/)

    assert.equal(seen.length, 1)
    const req = seen[0] as DriftRepairRequest
    assert.equal(req.param, 'email')
    assert.equal(req.op, 'fill')
    // Rowan is in the page's list of saved contacts and Sasha's name is typed in the form: neither leaves.
    assertNoRawValues(JSON.stringify(req))
    assert.ok(!req.maskedHtml.includes('<script'))
    // #email-address is declared in reusableTargets, so its words stay readable.
    assert.match(req.maskedHtml, /<label>Email<input id="email-address"/)

    const after = await compiler.loadProgram()
    assert.notEqual(after?.sha256, before?.sha256)
    assert.equal(after?.steps[2]?.target, '#email-address')
    assert.equal(after?.source_trace_sha256, before?.source_trace_sha256)

    // Run 3 uses the saved selector and asks for no repair.
    const run3 = await compiler.run(app.driver(), { name: 'Jordan Pike', email: 'jordan@example.com', contact_id: 'C-1003' })
    assert.equal(run3.outcome, 'VERIFIED', run3.reason)
    assert.deepEqual(run3.repaired, [])
    assert.equal(seen.length, 1)
})

test('a repaired selector that does not lead to a checked save is never saved', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.reopenKeys = 'params'
    const compiler = autoCompile(formAgent(), options(dir, { onDriftRepair: labelRepair([]), ...REPAIRABLE }))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    const before = await compiler.loadProgram()

    // The repair finds the moved field, but the store drops what goes into it.
    app.selectors.email = '#email-address'
    app.savedPage = (r) => `Contact saved. ${r.name} ID ${r.id}`
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.deepEqual(run.repaired, [{ stepIndex: 2, from: '#email', to: '#email-address' }])
    assert.equal((await compiler.loadProgram())?.sha256, before?.sha256)
    assert.equal((await compiler.loadProgram())?.steps[2]?.target, '#email')
})

test('a repair that points at the save control or at a field another step fills is refused', async (t) => {
    for (const answer of ['#save', '#contact-id']) {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        const compiler = autoCompile(formAgent(), options(dir, { onDriftRepair: () => answer }))
        assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
        app.selectors.email = '#email-address'
        const run = await compiler.run(app.driver(), SASHA)
        assert.equal(run.outcome, 'STOPPED', answer)
        assert.equal(run.submits, 0)
        assert.deepEqual(run.repaired, [])
        assert.equal(app.saveClicks, 1)
    }
})

test('without onDriftRepair, or when it has no answer, a drifted field stops before the save', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir, { onDriftRepair: () => null }))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    app.selectors.email = '#email-address'
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(run.submits, 0)
    assert.equal(app.savesFor('C-1002'), 0)
})
