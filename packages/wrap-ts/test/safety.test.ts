// One test or more for each blocking issue in the adversarial review of PR #2906.
import assert from 'node:assert/strict'
import { mkdirSync, utimesSync, writeFileSync } from 'node:fs'
import { hostname } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'

import {
    FileWorkLease,
    LeaseUnavailable,
    SaveNotSent,
    autoCompile,
    canonicalItemKey,
    canonicalJson,
    cloudPrepareGate,
    generateSigningKey,
    maskHtmlForRepair,
    settleOnce,
    zeroPhiPrepareCard,
    type AutoCompileOptions,
    type DriftRepairRequest,
    type FunctionAgent,
    type LeaseClaim,
    type StagedCard,
    type WorkLease,
} from '../src/index.js'
import { FakeFormApp, formAgent, tempDir } from './helpers.js'
import { pythonSkip, runPython } from './python.js'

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
        leaseWaitMs: 50,
        leasePollMs: 10,
        ...extra,
    }
}

const lease = (dir: string) => new FileWorkLease(join(dir, 'lease'))

/** An agent that fills the form like formAgent, with hooks to change what it does. */
function agentWith(steps: (d: Parameters<FunctionAgent>[0], p: Record<string, string | number | boolean>) => Promise<void>) {
    const agent = async (d: Parameters<FunctionAgent>[0], p: Record<string, string | number | boolean>) => {
        agent.calls += 1
        await steps(d, p)
    }
    agent.calls = 0
    return agent
}

// -- 1. replay must not save Run 1's data on the next record ------------------

test('#1 Run 1 left an optional field blank: Run 2 with a value for it stops, nothing is saved', async (t) => {
    for (const touch of [true, false]) {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        const agent = agentWith(async (d, p) => {
            await d.goto('http://app.test/contacts/new')
            await d.fill('#name', String(p.name))
            if (touch) await d.fill('#email', String(p.email))
            await d.fill('#contact-id', String(p.contact_id))
            await d.submit('#save')
        })
        const compiler = autoCompile(agent, options(dir))
        const run1 = await compiler.run(app.driver(), { ...ROWAN, email: '' })
        assert.equal(run1.outcome, 'VERIFIED', run1.reason)
        assert.equal(run1.compiled, true, run1.reason)

        const run2 = await compiler.run(app.driver(), SASHA)
        assert.equal(run2.outcome, 'STOPPED', run2.reason)
        assert.match(run2.reason, /email has a value but no step of the program types it/)
        assert.equal(run2.receipt.outcome, 'blocked')
        assert.equal(app.savesFor('C-1002'), 0, 'no record saved with the email dropped')
        assert.equal(agent.calls, 1)
        assert.equal(await lease(dir).status('crm', 'c-1002'), null, 'nothing was claimed')

        // Still blank in Run 2: the program fits and replays.
        const blank = await compiler.run(app.driver(), { ...SASHA, email: '' })
        assert.equal(blank.outcome, 'VERIFIED', blank.reason)
    }
})

test('#1 a formatted or combined value is not compiled as a literal', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', `${String(p.name).split(' ')[1]}, ${String(p.name).split(' ')[0]}`)
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    app.savedPage = (r) => `Contact saved. ${r.name} <${r.email}> ID ${r.id} Rowan Vale`
    const compiler = autoCompile(agent, options(dir))
    const run1 = await compiler.run(app.driver(), ROWAN)
    assert.equal(run1.compiled, false, run1.reason)
    assert.match(run1.reason, /not one parameter's value/)
    assert.equal(await compiler.loadProgram(), null)
})

test('#1 a record-specific URL is not compiled, whether it holds a parameter or an internal id', async (t) => {
    for (const url of ['http://app.test/contacts/C-1001/edit', 'http://app.test/contacts/48213/edit']) {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        const agent = agentWith(async (d, p) => {
            await d.goto(url)
            await d.fill('#name', String(p.name))
            await d.fill('#email', String(p.email))
            await d.fill('#contact-id', String(p.contact_id))
            await d.submit('#save')
        })
        const compiler = autoCompile(agent, options(dir))
        const run1 = await compiler.run(app.driver(), ROWAN)
        assert.equal(run1.outcome, 'VERIFIED', run1.reason)
        assert.equal(run1.compiled, false, url)
        assert.match(run1.reason, /Run 1's record/)
        assert.equal(await compiler.loadProgram(), null)
    }
})

test('#1 a cached program that types a fixed value refuses to replay it', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    // A Python-written program may hold one; rebuild a valid digest around it.
    const { parseProgram, sha256Hex } = await import('../src/index.js')
    const program = (await compiler.loadProgram())!
    const steps = program.steps.map((s) => (s.target === '#email' ? { ...s, param: null, value: 'rowan@example.com' } : s))
    const { sha256: _old, ...rest } = { ...program, steps, params: ['contact_id', 'name'] }
    void _old
    const body = { ...rest }
    const fixed = parseProgram({ ...body, sha256: sha256Hex(canonicalJson(body)) })
    writeFileSync(compiler.programPath, JSON.stringify(fixed))
    const run = await compiler.run(app.driver(), { name: SASHA.name, contact_id: SASHA.contact_id })
    assert.equal(run.outcome, 'STOPPED')
    assert.match(run.reason, /fixed value into #email/)
    assert.equal(app.savesFor('C-1002'), 0)
})

// -- 2. two submissions on one claim ------------------------------------------

test('#2 two overlapping submits: at most one click, and here none', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    let hookCalls = 0
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await Promise.allSettled([d.submit('#save'), d.submit('#save')])
    })
    const run = await autoCompile(
        agent,
        options(dir, {
            onBeforeCommit: async () => {
                hookCalls += 1
                await new Promise((r) => setTimeout(r, 20))
                return true
            },
        }),
    ).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.ok(app.saveClicks <= 1)
    assert.equal(app.saveClicks, 0, 'the second submit cancels the first')
    assert.equal(hookCalls, 1)
    assert.equal(run.receipt.outcome, 'blocked')
})

test('#2 a fill while the approval is pending is refused and cancels the save', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    let card: StagedCard | null = null
    const driver = app.driver()
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        const pending = d.submit('#save')
        await assert.rejects(d.fill('#name', 'Someone Else'), /being decided/)
        await pending
    })
    const run = await autoCompile(
        agent,
        options(dir, {
            onBeforeCommit: async (c) => {
                card = c
                await new Promise((r) => setTimeout(r, 20))
                return true
            },
        }),
    ).run(driver, ROWAN)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(app.saveClicks, 0)
    assert.equal((card as StagedCard | null)?.fields['#name'], 'Rowan Vale')
    assert.equal(driver.attempts.filter((a) => a === 'fill #name').length, 1, 'the late fill never reached the page')
})

test('#2 a submit while another action is still running is refused', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        const slow = d.fill('#contact-id', String(p.contact_id))
        await Promise.allSettled([slow, d.submit('#save')])
    })
    const driver = app.driver()
    const fill = driver.fill.bind(driver)
    driver.fill = async (t: string, v: string) => {
        await new Promise((r) => setTimeout(r, 10))
        return fill(t, v)
    }
    const run = await autoCompile(agent, options(dir)).run(driver, ROWAN)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(app.saveClicks, 0)
})

// -- 3. a plain click that saves ----------------------------------------------

test('#3 an alternate selector for Save, with commitTargets set: the record is held uncertain before the click', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.saveAliases = ['form button#save']
    const driver = app.driver()
    const click = driver.click.bind(driver)
    const rowsAtClick: (boolean | undefined)[] = []
    driver.click = async (target: string) => {
        rowsAtClick.push((await lease(dir).status('crm', 'c-1001'))?.uncertain)
        return click(target)
    }
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.click('form button#save')
    })
    const compiler = autoCompile(agent, options(dir, { commitTargets: ['#save'], onBeforeCommit: () => true }))
    const run = await compiler.run(driver, ROWAN)
    assert.deepEqual(rowsAtClick, [true], 'the hold was durable before the click went out')
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(run.receipt.outcome, 'uncertain')
    assert.equal(app.savesFor('C-1001'), 1)
    const retry = await compiler.run(app.driver(), ROWAN)
    assert.match(retry.reason, /HELD_UNCERTAIN/)
    assert.equal(app.savesFor('C-1001'), 1, 'no second save')
})

test('#3 a refused card after a plain click keeps the record held', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.click('#details-tab')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const run = await autoCompile(agent, options(dir, { commitTargets: ['#save'], onBeforeCommit: () => false })).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(run.receipt.outcome, 'uncertain')
    assert.equal((await lease(dir).status('crm', 'c-1001'))?.uncertain, true)

    // Declared as never saving, the same click doesn't hold the record.
    const dir2 = tempDir(t)
    const safe = await autoCompile(
        agent,
        options(dir2, { commitTargets: ['#save'], safeClickTargets: ['#details-tab'], onBeforeCommit: () => false }),
    ).run(app.driver(), ROWAN)
    assert.equal(safe.receipt.outcome, 'blocked')
    assert.equal((await lease(dir2).status('crm', 'c-1001'))?.state, 'RELEASED')
})

test('#3 warm replay holds the record before a recorded click, and keeps it held if a later step fails', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.click('#details-tab')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const compiler = autoCompile(agent, options(dir))
    const run1 = await compiler.run(app.driver(), ROWAN)
    assert.equal(run1.compiled, true, run1.reason)

    const driver = app.driver()
    const click = driver.click.bind(driver)
    const seen: (boolean | undefined)[] = []
    driver.click = async (target: string) => {
        if (target === '#details-tab') seen.push((await lease(dir).status('crm', 'c-1002'))?.uncertain)
        return click(target)
    }
    const run2 = await compiler.run(driver, SASHA)
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.deepEqual(seen, [true])
    assert.equal((await lease(dir).status('crm', 'c-1002'))?.state, 'COMMITTED')

    app.selectors.email = '#email-address'
    const run3 = await compiler.run(app.driver(), { name: 'Jordan Pike', email: 'jordan@example.com', contact_id: 'C-1003' })
    assert.equal(run3.outcome, 'STOPPED')
    assert.equal(run3.receipt.outcome, 'uncertain')
    assert.match(run3.reason, /a click before it may have saved/)
    assert.equal((await lease(dir).status('crm', 'c-1003'))?.uncertain, true)
})

// -- 4. strict replay must reopen ---------------------------------------------

test('#4 a program compiled with requireReopen: false still reopens under the default policy', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    await autoCompile(formAgent(), options(dir, { requireReopen: false })).run(app.driver({ reopen: false }), ROWAN)
    app.dropField = 'email'
    const run = await autoCompile(formAgent(), options(dir)).run(app.driver(), SASHA)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(run.receipt.outcome, 'refuted')
    assert.equal(run.receipt.checked_how, 'reopened')
    assert.match(run.reason, /reopened:#email not shown/)
})

// -- 5. a missing record is not a positive read-back --------------------------

test('#5 an id-only form whose record is missing: the echoed id is not evidence', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.persist = false
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const run = await autoCompile(agent, options(dir)).run(app.driver(), { contact_id: 'C-1001' })
    assert.match(app.recordText('C-1001'), /C-1001/, 'the missing-record page echoes the id')
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.match(run.reason, /only the values used to look the record up/)
    assert.equal((await lease(dir).status('crm', 'c-1001'))?.uncertain, true)
})

test('#5 "not found" wording, null and a record whose field differs all refute; matching fields verify', async (t) => {
    const cases: [unknown, string, RegExp | null][] = [
        ['No results for Rowan Vale rowan@example.com C-1001', 'STOPPED', /error text no results/],
        [null, 'STOPPED', /record was not found/],
        [{ '#name': 'Rowan Vale', '#email': 'other@example.com', '#contact-id': 'C-1001' }, 'STOPPED', /#email holds a different value/],
        [{ '#name': 'rowan  vale', '#email': 'rowan@example.com', '#contact-id': 'C-1001' }, 'VERIFIED', null],
    ]
    for (const [answer, outcome, why] of cases) {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        const driver = { ...app.driver(), reopenText: () => answer as string }
        const run = await autoCompile(formAgent(), options(dir)).run(driver, ROWAN)
        assert.equal(run.outcome, outcome, run.reason)
        if (why) {
            assert.match(run.reason, why)
            assert.equal(run.receipt.outcome, 'refuted')
        }
    }
})

// -- 6. repair masking --------------------------------------------------------

test('#6 a ">" inside a quoted attribute, custom names and ids never reach the repair hook', () => {
    const html =
        '<form><input value="x>Rowan Vale" data-rowan-vale="C-1001"><x-patient-c1001 title=\'a > Rowan\'>Sasha</x-patient-c1001>' +
        '<label>Email<input id="email"></label></form>'
    const masked = maskHtmlForRepair(html, [ROWAN.name])
    for (const raw of ['Rowan', 'rowan', 'Vale', 'vale', 'C-1001', '1001', 'Sasha', 'patient', 'c1001']) {
        assert.ok(!masked.html.replace(/SYM_[0-9A-F]{8}/g, 'SYM').includes(raw), `${raw} in ${masked.html}`)
    }
    assert.match(masked.html, /<label>Email<input id="email"><\/label>/)
    assert.equal(masked.unmask(masked.html), html)
})

test('#6 input the masker cannot parse throws, and the run asks for no repair', async (t) => {
    for (const bad of ['<input value="Rowan', '<div title=Rowan"x>', '<!-- Rowan', '<script>Rowan', '<?xml Rowan?>', '<!ENTITY Rowan>']) {
        assert.throws(() => maskHtmlForRepair(bad), /can't mask this page/, bad)
    }
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const seen: DriftRepairRequest[] = []
    const compiler = autoCompile(formAgent(), options(dir, { onDriftRepair: (r) => (seen.push(r), '#email-address') }))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    app.selectors.email = '#email-address'
    const driver = app.driver()
    driver.html = () => `<form><input id="email-address" value="${SASHA.name}></form>`
    const run = await compiler.run(driver, SASHA)
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(seen.length, 0)
    assert.equal(app.savesFor('C-1002'), 0)
})

// -- 7. the prepare card ------------------------------------------------------

test('#7 a value the agent typed on its own is scrubbed from labels, selectors and the summary', () => {
    const card = zeroPhiPrepareCard(
        {
            workflowId: 'new-contact',
            app: 'crm',
            itemKey: 'c-1001',
            commitTarget: 'button[title="Save Vale"]',
            fields: { '[aria-label="Rowan"]': 'Rowan Vale', '#contact-id': 'C-1001', '#status': 'active' },
            params: { contact_id: 'C-1001' },
            steps: [{ op: 'fill', target: '#middle', value: 'Quill', param: null, check: true }],
        },
        'ac_fixed',
    )
    const out = JSON.stringify(card)
    for (const raw of ['Rowan', 'Vale', 'C-1001', 'Quill']) assert.ok(!out.includes(raw), `${raw} in ${out}`)
    assert.equal(card.control_labels['0'], '(not sent)')
    assert.equal(card.control_labels['1'], '#contact-id')
    assert.equal(card.workflow_summary, '(not sent)')
})

// -- 8. a late approval -------------------------------------------------------

test('#8 an approval that arrives after the deadline is refused', async () => {
    let now = 0
    const card: StagedCard = { workflowId: 'w', app: 'crm', itemKey: 'k', commitTarget: '#save', fields: {}, params: {}, steps: [] }
    let cardId = ''
    const fetchImpl = (async (_url: string, init: RequestInit) => {
        if (init.method === 'POST') {
            cardId = JSON.parse(String(init.body)).card.card_id
            return new Response(JSON.stringify({ accepted: true }))
        }
        now += 5_000 // the status call is slow: it returns after the deadline
        return new Response(JSON.stringify({ card_id: cardId, status: 'approved' }))
    }) as typeof fetch
    const gate = cloudPrepareGate('http://q.test', { timeoutMs: 1_000, fetch: fetchImpl, now: () => now, sleep: async () => {} })
    assert.equal(await gate(card), false)
    assert.equal(gate.lastStatus, 'timed out while pending')

    // A poll that would start after the deadline is never sent.
    let polls = 0
    now = 0
    const slowSleep = cloudPrepareGate('http://q.test', {
        timeoutMs: 1_000,
        pollMs: 10,
        now: () => now,
        sleep: async () => void (now += 60_000),
        fetch: (async (_u: string, init: RequestInit) => {
            if (init.method === 'POST') {
                cardId = JSON.parse(String(init.body)).card.card_id
                return new Response(JSON.stringify({ accepted: true }))
            }
            polls += 1
            return new Response(JSON.stringify({ card_id: cardId, status: polls === 1 ? 'pending' : 'approved' }))
        }) as typeof fetch,
    })
    assert.equal(await slowSleep(card), false)
    assert.equal(polls, 1)
})

// -- 9. the file lock and stored rows -----------------------------------------

test('#9 a lock held by a live process is never broken for being old; a dead owner\'s lock is', async (t) => {
    const dir = tempDir(t)
    const probe = new FileWorkLease(dir)
    await probe.claim('crm', 'k') // creates the directory and learns the lock name
    const lockName = (await import('node:fs')).readdirSync(dir).find((f) => f.endsWith('.json'))!.replace('.json', '.lock')
    const lockDir = join(dir, lockName)
    const plant = (pid: number) => {
        mkdirSync(lockDir)
        writeFileSync(join(lockDir, 'owner'), JSON.stringify({ pid, host: hostname(), token: 'planted' }))
        const old = new Date(Date.now() - 3_600_000)
        utimesSync(lockDir, old, old)
    }
    plant(process.ppid) // alive, and not us
    const contender = new FileWorkLease(dir, { staleLockMs: 10, lockTimeoutMs: 200 })
    await assert.rejects(contender.status('crm', 'k').then(() => contender.claim('crm', 'k')), LeaseUnavailable)
    ;(await import('node:fs')).rmSync(lockDir, { recursive: true })

    plant(2 ** 22 + 12345) // no such process
    const claim = await contender.claim('crm', 'k')
    assert.equal(claim.decision, 'WAIT', 'the stale lock was broken and the row read')
})

test('#9 a stored row with an unknown state is never read as free', async (t) => {
    const dir = tempDir(t)
    const a = new FileWorkLease(dir)
    await a.claim('crm', 'k')
    const fs = await import('node:fs')
    const row = join(dir, fs.readdirSync(dir).find((f) => f.endsWith('.json'))!)
    const rec = JSON.parse(fs.readFileSync(row, 'utf8'))
    fs.writeFileSync(row, JSON.stringify({ ...rec, state: 'ARCHIVED' }))
    await assert.rejects(new FileWorkLease(dir).claim('crm', 'k'), LeaseUnavailable)
    fs.writeFileSync(row, JSON.stringify({ ...rec, fence: 'one' }))
    await assert.rejects(new FileWorkLease(dir).claim('crm', 'k'), LeaseUnavailable)
})

// -- 10. settlement after a driver error --------------------------------------

function claimOn(dir: string) {
    const l = new FileWorkLease(dir)
    return { l, claim: l.claim('crm', 'k') }
}

test('#10 ECONNREFUSED from the click callback is not proof the save never left', async (t) => {
    const { l, claim } = claimOn(tempDir(t))
    const c = await claim
    const result = await settleOnce({
        submit: async () => {
            // The write went out; a follow-up request was refused.
            throw Object.assign(new Error('connect ECONNREFUSED'), { code: 'ECONNREFUSED' })
        },
        readBack: async () => 'UNKNOWN',
        lease: l,
        claim: c,
        options: FAST,
    })
    assert.equal(result.submitStatus, 'UNKNOWN', 'ECONNREFUSED is not read as NOT_SENT')
    assert.equal(result.outcome, 'COMPLETED_UNVERIFIED')
    assert.equal((await l.status('crm', 'k'))?.uncertain, true)
})

test('#10 SaveNotSent releases the item; a failed release does not report RETRY_SAFE', async (t) => {
    const { l, claim } = claimOn(tempDir(t))
    const c = await claim
    const sent = await settleOnce({ submit: async () => { throw new SaveNotSent('button disabled') }, readBack: async () => 'UNKNOWN', lease: l, claim: c, options: FAST })
    assert.equal(sent.outcome, 'RETRY_SAFE')
    assert.equal((await l.status('crm', 'k'))?.state, 'RELEASED')

    const stuck: WorkLease = Object.assign(Object.create(l), { release: async () => false })
    const c2 = await l.claim('crm', 'k')
    const notReleased = await settleOnce({ submit: async () => { throw new SaveNotSent('x') }, readBack: async () => 'UNKNOWN', lease: stuck, claim: c2, options: FAST })
    assert.notEqual(notReleased.outcome, 'RETRY_SAFE')
    assert.equal((await l.status('crm', 'k'))?.uncertain, true)
})

test('#10 a refused lease commit shows in the settle outcome', async (t) => {
    const { l, claim } = claimOn(tempDir(t))
    const c: LeaseClaim = await claim
    const refusing: WorkLease = Object.assign(Object.create(l), { commit: async () => false })
    const result = await settleOnce({ submit: async () => undefined, readBack: async () => 'PRESENT', lease: refusing, claim: c, options: FAST })
    assert.equal(result.outcome, 'COMMIT_REFUSED')
    assert.equal(result.leaseCommitted, false)
})

// -- 11. a bad signing key ----------------------------------------------------

test('#11 a bad signing key is refused before any driver call', async (t) => {
    const app = new FakeFormApp()
    const agent = formAgent()
    const { generateKeyPairSync } = await import('node:crypto')
    const rsa = generateKeyPairSync('rsa', { modulusLength: 1024 }).privateKey.export({ type: 'pkcs8', format: 'pem' }).toString()
    for (const signingKey of ['not a key', rsa, KEYS.publicKeyPem]) {
        assert.throws(() => autoCompile(agent, options(tempDir(t), { signingKey })), TypeError)
    }
    assert.equal(agent.calls, 0)
    assert.equal(app.saveAttempts, 0)
})

// -- receipts and keys across languages ---------------------------------------

test('canonical JSON sorts keys by code point, as Python does', { skip: pythonSkip }, () => {
    const value = { '': 1, '\u{10000}': 2, a: { 'é': 1, z: 2 } }
    const py = runPython('import json, sys; v = json.load(sys.stdin); print(json.dumps(json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=True)))', value)
    assert.equal(canonicalJson(value), py)
})

test('canonicalItemKey matches Python canonical_item_key, casefold included', { skip: pythonSkip }, () => {
    const parts = [['  Straße ', 'ΣΊΣΥΦΟΣ'], ['ＡＢＣ  def', 'ﬁle'], ['Ꭰꭰ', 'İı'], ['a\u001fb', ' x　y']]
    const py = runPython(
        'import json, sys\nfrom openadapt.transducer_concurrency import canonical_item_key\nprint(json.dumps([canonical_item_key(*p) for p in json.load(sys.stdin)]))',
        parts,
    ) as string[]
    assert.deepEqual(
        parts.map((p) => canonicalItemKey(...p)),
        py,
    )
})
