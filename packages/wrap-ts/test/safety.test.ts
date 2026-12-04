// One test or more for each blocking issue in the adversarial reviews of PR #2906
// (the first review, the re-review of 2a528d9c, marked "re-review", the third
// review of f4cbe2c5, marked "third review", the fourth review of 96300fe4,
// marked "fourth review", and the fifth review of ec472bc7, marked "fifth
// review").
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { chmodSync, mkdirSync, utimesSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { hostname } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

import {
    FileWorkLease,
    LeaseConfigError,
    LeaseUnavailable,
    RemoteWorkLease,
    SaveNotSent,
    autoCompile,
    canonicalItemKey,
    canonicalJson,
    cloudPrepareGate,
    leaseItemDigest,
    sha256Hex,
    generateSigningKey,
    maskHtmlForRepair,
    settleOnce,
    zeroPhiPrepareCard,
    type AutoCompileOptions,
    type CompiledProgram,
    type DriftRepairRequest,
    type FunctionAgent,
    type LeaseClaim,
    type StagedCard,
    type WorkLease,
    verifyReceipt,
} from '../src/index.js'
import { FORM_TARGETS, FakeFormApp, TimeoutError, close, formAgent, leaseServer, listen, tempDir } from './helpers.js'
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
        reusableUrls: ['http://app.test/contacts/new'],
        reusableTargets: FORM_TARGETS,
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

test('#1 re-review: an edit URL with an alphabetic slug is not compiled, so record 2 never opens record 1', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    // Each record's edit page has its own letters-only slug: no digit, no parameter value.
    const slugs: Record<string, string> = { 'C-1001': 'abcdef', 'C-1002': 'ghijkl' }
    const agent = agentWith(async (d, p) => {
        await d.goto(`http://app.test/contacts/${slugs[String(p.contact_id)]}/edit`)
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const compiler = autoCompile(agent, options(dir))
    const run1 = await compiler.run(app.driver(), ROWAN)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    assert.equal(run1.compiled, false)
    assert.match(run1.reason, /not in reusableUrls/)
    assert.equal(await compiler.loadProgram(), null)
    // Run 2 is another cold run through the agent, on Sasha's own URL.
    const driver = app.driver()
    const gotos: string[] = []
    const goto = driver.goto!.bind(driver)
    driver.goto = (u: string) => (gotos.push(u), goto(u))
    const run2 = await compiler.run(driver, SASHA)
    assert.equal(run2.mode, 'cold')
    assert.ok(gotos.every((u) => !u.includes('abcdef')), gotos.join(' '))
})

test('#1 re-review: a cached program whose goto is not in reusableUrls stops on load', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const edit = 'http://app.test/contacts/abcdef/edit'
    const agent = agentWith(async (d, p) => {
        await d.goto(edit)
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    // Compiled while the URL was declared reusable (or by an older version, or elsewhere).
    assert.equal((await autoCompile(agent, options(dir, { reusableUrls: [edit] })).run(app.driver(), ROWAN)).compiled, true)
    const driver = app.driver()
    const run = await autoCompile(agent, options(dir)).run(driver, SASHA)
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(run.mode, 'warm')
    assert.match(run.reason, /not in reusableUrls/)
    assert.deepEqual(driver.attempts, [])
    assert.equal(app.savesFor('C-1002'), 0)
    assert.equal(await lease(dir).status('crm', 'c-1002'), null)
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

test('#2 re-review: a submit the agent did not await decides the result before it is signed', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.saveDelayMs = 30
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        void d.submit('#save') // returns while the click is still in flight
    })
    const run = await autoCompile(agent, options(dir)).run(app.driver(), ROWAN)
    assert.equal(app.savesFor('C-1001'), 1)
    assert.equal(run.outcome, 'VERIFIED', run.reason)
    assert.equal(run.receipt.outcome, 'confirmed')
    assert.equal(run.receipt.dispatched, true)
    assert.equal((await lease(dir).status('crm', 'c-1001'))?.state, 'COMMITTED')
})

test('#2 re-review: a call the agent starts after the result is decided never reaches the page', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    let late: Promise<unknown> | null = null
    const agent = agentWith(async (d) => {
        setTimeout(() => {
            late = d.submit('#save')
            late.catch(() => {}) // checked below
        }, 30)
    })
    const driver = app.driver()
    const run = await autoCompile(agent, options(dir)).run(driver, ROWAN)
    assert.equal(run.outcome, 'STOPPED')
    await new Promise((r) => setTimeout(r, 60))
    await assert.rejects(late as unknown as Promise<unknown>, /the run is over/)
    assert.equal(app.saveAttempts, 0)
})

// -- 3. a plain click that saves ----------------------------------------------

test('#3 re-review: an alternate Save selector never reaches the driver, before or after approval', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.saveAliases = ['form button#save']
    const driver = app.driver()
    let hookCalls = 0
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.click('form button#save')
    })
    const compiler = autoCompile(agent, options(dir, { commitTargets: ['#save'], onBeforeCommit: () => (hookCalls++, true) }))
    const run = await compiler.run(driver, ROWAN)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.match(run.reason, /not in commitTargets or safeClickTargets/)
    assert.ok(!driver.attempts.includes('click form button#save'), 'the alias click was never sent')
    assert.equal(hookCalls, 0)
    assert.equal(app.saveAttempts, 0)
    assert.equal(app.savesFor('C-1001'), 0)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(run.receipt.dispatched, false)
    assert.equal((await lease(dir).status('crm', 'c-1001'))?.state, 'RELEASED')
})

test('#3 re-review: after a refused alias click, submit sends exactly one Save click', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.saveAliases = ['form button#save']
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await assert.rejects(d.click('form button#save'), /might save outside the gate/)
        await d.submit('#save')
    })
    const run = await autoCompile(agent, options(dir)).run(app.driver(), ROWAN)
    // The refused click never reached the page, so the gated submit is the only save.
    assert.equal(run.outcome, 'VERIFIED', run.reason)
    assert.equal(app.saveAttempts, 1)
    assert.equal(app.savesFor('C-1001'), 1)
    assert.equal(run.submits, 1)
})

test('#3 an undeclared click is refused; a declared safe click is sent and replayed', async (t) => {
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.click('#details-tab')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const refused = await autoCompile(agent, options(dir)).run(app.driver(), ROWAN)
    assert.equal(refused.outcome, 'STOPPED')
    assert.equal(app.tabClicks, 0)
    assert.equal(refused.receipt.outcome, 'blocked')
    assert.equal((await lease(dir).status('crm', 'c-1001'))?.state, 'RELEASED')

    const dir2 = tempDir(t)
    const safe = autoCompile(agent, options(dir2, { safeClickTargets: ['#details-tab'], reusableTargets: [...FORM_TARGETS, '#details-tab'] }))
    const run1 = await safe.run(app.driver(), ROWAN)
    assert.equal(run1.compiled, true, run1.reason)
    const run2 = await safe.run(app.driver(), SASHA)
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.equal(app.tabClicks, 2)
    assert.throws(() => autoCompile(agent, options(dir2, { commitTargets: ['#save'], safeClickTargets: ['#save'] })), RangeError)
})

test('#3 re-review: a cached program with a click outside safeClickTargets stops before anything', async (t) => {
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
    const tabTargets = [...FORM_TARGETS, '#details-tab']
    assert.equal(
        (await autoCompile(agent, options(dir, { safeClickTargets: ['#details-tab'], reusableTargets: tabTargets })).run(app.driver(), ROWAN)).compiled,
        true,
    )
    const driver = app.driver()
    const run = await autoCompile(agent, options(dir, { reusableTargets: tabTargets })).run(driver, SASHA)
    assert.equal(run.outcome, 'STOPPED')
    assert.match(run.reason, /not in safeClickTargets/)
    assert.deepEqual(driver.attempts, [])
    assert.equal(await lease(dir).status('crm', 'c-1002'), null)
})

test('#3 re-review: a claim an earlier write already marked uncertain sends nothing and stays held', async (t) => {
    const { l, claim } = claimOn(tempDir(t))
    const c = await claim
    await l.markUncertain(c, 'earlier_write')
    let calls = 0
    const result = await settleOnce({
        submit: async () => {
            calls += 1
            throw new SaveNotSent('button disabled')
        },
        readBack: async () => 'UNKNOWN',
        lease: l,
        claim: c,
        options: FAST,
    })
    assert.equal(result.outcome, 'NEEDS_RECONCILE')
    assert.equal(calls, 0)
    assert.equal(result.dispatched, false)
    const row = await l.status('crm', 'k')
    assert.equal(row?.state, 'PENDING')
    assert.equal(row?.uncertain, true)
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
    assert.match(run.reason, /reopened:#email holds a different value/)
})

test('#4 re-review: replay that clears a field is refuted when the record still holds the old value', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir))
    assert.equal((await compiler.run(app.driver(), ROWAN)).compiled, true)
    const driver = app.driver()
    // The store kept the old email although the replay typed an empty one.
    driver.reopenText = () => ({ '#name': SASHA.name, '#email': 'old@example.com', '#contact-id': SASHA.contact_id })
    const run = await compiler.run(driver, { ...SASHA, email: '' })
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.match(run.reason, /reopened:#email holds a different value/)
    assert.equal(run.receipt.outcome, 'refuted')
    assert.equal((await lease(dir).status('crm', 'c-1002'))?.uncertain, true)

    // The record really emptied: VERIFIED.
    const ok = app.driver()
    ok.reopenText = () => ({ '#name': 'Jordan Pike', '#email': '', '#contact-id': 'C-1003' })
    const cleared = await compiler.run(ok, { name: 'Jordan Pike', email: '', contact_id: 'C-1003' })
    assert.equal(cleared.outcome, 'VERIFIED', cleared.reason)
})

// -- 5. a missing record is not a positive read-back --------------------------

test('#5 re-review: "No contact C-1042" for a record named Contact never confirms', async (t) => {
    const params = { name: 'Contact', email: 'c@example.com', contact_id: 'C-1042' }
    for (const shape of ['text', 'fields'] as const) {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        app.persist = false // the success page still shows every value
        const driver = app.driver()
        if (shape === 'text') driver.reopenText = (p) => app.recordText(String(p.contact_id)) as never
        const run = await autoCompile(formAgent(), options(dir, { requireReopen: true })).run(driver, params)
        assert.equal(app.recordText('C-1042'), 'No contact C-1042')
        assert.equal(run.outcome, 'STOPPED', run.reason)
        assert.notEqual(run.receipt.outcome, 'confirmed')
        assert.equal(run.compiled, false)
        assert.match(run.reason, shape === 'text' ? /text can't tie a value to its field/ : /record was not found/)
        const row = await lease(dir).status('crm', 'c-1042')
        assert.equal(row?.state, 'PENDING', 'the lease is not committed')
        assert.equal(row?.uncertain, true)
    }
})

test('#5 an id-only form whose record is missing is refuted', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.persist = false
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const run = await autoCompile(agent, options(dir)).run(app.driver(), { contact_id: 'C-1001' })
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.match(run.reason, /record was not found/)
    assert.equal((await lease(dir).status('crm', 'c-1001'))?.uncertain, true)
})

test('#5 null, a missing field and a different field refute; text proves nothing; matching fields verify', async (t) => {
    const cases: [unknown, string, string, RegExp | null][] = [
        ['Rowan Vale rowan@example.com C-1001', 'STOPPED', 'uncertain', /text can't tie/],
        [null, 'STOPPED', 'refuted', /record was not found/],
        [{ '#name': 'Rowan Vale', '#email': 'other@example.com', '#contact-id': 'C-1001' }, 'STOPPED', 'refuted', /#email holds a different value/],
        [{ '#name': 'Rowan Vale', '#contact-id': 'C-1001' }, 'STOPPED', 'refuted', /#email is not in the record/],
        [{ '#name': 'rowan  vale', '#email': 'rowan@example.com', '#contact-id': 'C-1001' }, 'VERIFIED', 'confirmed', null],
    ]
    for (const [answer, outcome, receipt, why] of cases) {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        const driver = { ...app.driver(), reopenText: () => answer as never }
        const run = await autoCompile(formAgent(), options(dir)).run(driver, ROWAN)
        assert.equal(run.outcome, outcome, run.reason)
        assert.equal(run.receipt.outcome, receipt)
        if (why) assert.match(run.reason, why)
    }
})

// -- 6. repair masking --------------------------------------------------------

test('#6 a ">" inside a quoted attribute, custom names and ids never reach the repair hook', () => {
    const html =
        '<form><input value="x>Rowan Vale" data-rowan-vale="C-1001"><x-patient-c1001 title=\'a > Rowan\'>Sasha</x-patient-c1001>' +
        '<label>Email<input id="email"></label></form>'
    const masked = maskHtmlForRepair(html, [ROWAN.name], { staticLabels: ['Email'], staticSelectors: ['#email'] })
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

test('#6 re-review: a typed check mark and another record\'s "outpatient" never reach the repair hook', () => {
    const html =
        '<form><label>Status<input id="status" value="✓"></label>' +
        '<label>Visit<input name="visit" value="Outpatient" title="Outpatient"></label></form>' +
        '<ul><li data-row="r-77">Outpatient</li><li>Email</li></ul>'
    const masked = maskHtmlForRepair(html, ['✓'], { staticLabels: ['Status'], staticSelectors: ['#status'] })
    const visible = masked.html.replace(/SYM_[0-9A-F]{8}/g, 'SYM')
    for (const raw of ['✓', 'Outpatient', 'outpatient', 'r-77', '<li>Email']) assert.ok(!visible.includes(raw), `${raw} in ${masked.html}`)
    // Declared labels and selector attributes stay readable for the repair agent.
    assert.match(masked.html, /<label>Status<input id="status" value="SYM_[0-9A-F]{8}">/)
    // "Visit" is not a declared label and "visit" not a common form word, so both are masked; value and title go whole.
    assert.match(masked.html, /<label>SYM_[0-9A-F]{8}<input name="SYM_[0-9A-F]{8}" value="(SYM_[0-9A-F]{8})" title="\1">/)
    assert.equal(masked.unmask(masked.html), html)
    // A selector or an error that holds the check mark is masked too.
    assert.ok(!masked.mask('input[value="✓"]').includes('✓'))
})

test('#6 re-review: the hook gets a masked page with no value of this or another record', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const seen: DriftRepairRequest[] = []
    const compiler = autoCompile(
        formAgent(),
        options(dir, { onDriftRepair: (r) => (seen.push(r), '#email-address'), reusableTargets: [...FORM_TARGETS, '#email-address'] }),
    )
    app.reopenKeys = 'params'
    await compiler.run(app.driver(), { ...ROWAN, name: 'Outpatient ✓' })
    app.selectors.email = '#email-address'
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(run.outcome, 'VERIFIED', run.reason)
    assert.equal(seen.length, 1)
    const out = JSON.stringify(seen[0]).replace(/SYM_[0-9A-F]{8}/g, 'SYM')
    for (const raw of ['Outpatient', '✓', 'Rowan', 'rowan@example.com', 'C-1001', 'Sasha']) assert.ok(!out.includes(raw), `${raw} in ${out}`)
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
            bindings: { '[aria-label="Rowan"]': null, '#contact-id': 'contact_id', '#status': null },
            params: { contact_id: 'C-1001' },
            steps: [{ op: 'fill', target: '#middle', value: 'Quill', param: null, check: true }],
        },
        'ac_fixed',
    )
    const out = JSON.stringify(card)
    for (const raw of ['Rowan', 'Vale', 'C-1001', 'Quill']) assert.ok(!out.includes(raw), `${raw} in ${out}`)
    assert.equal(card.control_labels['0'], 'field_1')
    assert.equal(card.control_labels['1'], 'field_2')
    assert.equal(card.workflow_summary, 'new-contact: 3 field(s) staged')
})

test('#7 re-review: a typed value equal to a parameter name is not sent as that binding', () => {
    const card = zeroPhiPrepareCard(
        {
            workflowId: 'new-contact',
            app: 'crm',
            itemKey: 'c-1001',
            commitTarget: '#save',
            fields: { '#contact-id': 'C-1001', '#note': 'contact_id' },
            bindings: { '#contact-id': 'contact_id', '#note': null },
            params: { contact_id: 'C-1001' },
            steps: [],
        },
        'ac_fixed',
    )
    assert.ok(!JSON.stringify(card).includes('contact_id'), JSON.stringify(card))
    assert.equal(card.staged_bindings['0'], '$param_1')
    assert.equal(card.staged_bindings['1'], '(not sent)')
})

test('#7 re-review: a row id only in a selector is never sent; trusted labels are', () => {
    const staged: StagedCard = {
        workflowId: 'new-contact',
        app: 'crm',
        itemKey: 'c-1001',
        commitTarget: 'tr[data-row="r-77"] button.save',
        fields: { 'tr[data-row="r-77"] input.name': 'Rowan Vale', '#email': 'rowan@example.com' },
        bindings: { 'tr[data-row="r-77"] input.name': 'name', '#email': 'email' },
        params: { name: 'Rowan Vale', email: 'rowan@example.com' },
        steps: [],
    }
    const card = zeroPhiPrepareCard(staged, 'ac_fixed', {
        labels: { '#email': 'Email', 'tr[data-row="r-77"] input.name': 'Rowan' },
        paramNames: ['name', 'email'],
    })
    const out = JSON.stringify(card)
    for (const raw of ['r-77', 'data-row', 'Rowan', 'button.save']) assert.ok(!out.includes(raw), `${raw} in ${out}`)
    assert.deepEqual(card.control_selectors, { 0: 'field_1', 1: 'field_2' })
    assert.deepEqual(card.control_labels, { 0: 'field_1', 1: 'Email' })
    assert.deepEqual(card.staged_bindings, { 0: '$name', 1: '$email' })
})

// -- 8. a late approval -------------------------------------------------------

test('#8 an approval that arrives after the deadline is refused', async () => {
    let now = 0
    const card: StagedCard = { workflowId: 'w', app: 'crm', itemKey: 'k', commitTarget: '#save', fields: {}, bindings: {}, params: {}, steps: [] }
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

test('#8 re-review: a slow enqueue uses up the approval window', async () => {
    let now = 0
    let polls = 0
    const card: StagedCard = { workflowId: 'w', app: 'crm', itemKey: 'k', commitTarget: '#save', fields: {}, bindings: {}, params: {}, steps: [] }
    let cardId = ''
    const gate = cloudPrepareGate('http://q.test', {
        timeoutMs: 1_000,
        now: () => now,
        sleep: async () => {},
        fetch: (async (_u: string, init: RequestInit) => {
            if (init.method === 'POST') {
                cardId = JSON.parse(String(init.body)).card.card_id
                now += 5_000 // the enqueue acknowledgment arrives after the deadline
                return new Response(JSON.stringify({ accepted: true }))
            }
            polls += 1
            return new Response(JSON.stringify({ card_id: cardId, status: 'approved' }))
        }) as typeof fetch,
    })
    assert.equal(await gate(card), false)
    assert.equal(gate.lastStatus, 'timed out while pending')
    assert.equal(polls, 0, 'no status request after the deadline')
})

// -- 9. the file lock and stored rows -----------------------------------------

test('#9 re-review: no lock is ever broken, live or dead owner; recovery is by hand', async (t) => {
    const dir = tempDir(t)
    const probe = new FileWorkLease(dir)
    await probe.claim('crm', 'k') // creates the directory and learns the lock name
    const fs = await import('node:fs')
    const lockName = fs.readdirSync(dir).find((f) => f.endsWith('.json'))!.replace('.json', '.lock')
    const lockDir = join(dir, lockName)
    const plant = (pid: number) => {
        mkdirSync(lockDir)
        writeFileSync(join(lockDir, 'owner'), JSON.stringify({ pid, host: hostname(), token: 'planted' }))
        const old = new Date(Date.now() - 3_600_000)
        utimesSync(lockDir, old, old)
    }
    const contender = new FileWorkLease(dir, { lockTimeoutMs: 200 })
    for (const pid of [process.ppid, 2 ** 22 + 12345]) {
        plant(pid) // alive and not us; then no such process
        await assert.rejects(contender.claim('crm', 'k'), LeaseUnavailable)
        await assert.rejects(contender.status('crm', 'k').then(() => contender.claim('crm', 'k')), LeaseUnavailable)
        // The lock was not moved or replaced: same owner, nothing set aside.
        assert.equal(JSON.parse(fs.readFileSync(join(lockDir, 'owner'), 'utf8')).token, 'planted')
        assert.deepEqual(fs.readdirSync(dir).filter((f) => f.includes('.stale')), [])
        fs.rmSync(lockDir, { recursive: true })
    }
    await assert.rejects(
        (plant(2 ** 22 + 12345), contender.claim('crm', 'k')),
        /no longer runs; nothing was done/,
    )
    fs.rmSync(lockDir, { recursive: true }) // a person checked and removed it
    assert.equal((await contender.claim('crm', 'k')).decision, 'WAIT')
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

test('#11 re-review: a NaN parameter is refused before any claim or driver call', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const agent = formAgent()
    const driver = app.driver()
    for (const bad of [Number.NaN, Number.POSITIVE_INFINITY]) {
        await assert.rejects(autoCompile(agent, options(dir)).run(driver, { ...ROWAN, email: bad }), TypeError)
    }
    assert.equal(agent.calls, 0)
    assert.deepEqual(driver.attempts, [])
    assert.equal(app.saves.length, 0)
    assert.equal(await lease(dir).status('crm', 'c-1001'), null)
})

// -- receipt privacy and the lease holder (re-review) ------------------------

test('re-review: the signed reason is a code; a declined URL with the record id stays local', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const agent = agentWith(async (d, p) => {
        await d.goto(`http://app.test/contacts/${p.contact_id}/edit`)
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const run = await autoCompile(agent, options(dir)).run(app.driver(), ROWAN)
    assert.equal(run.compiled, false)
    assert.match(run.reason, /C-1001/, 'the local reason names the URL')
    assert.equal(run.reasonCode, 'verified_not_compiled')
    assert.equal(run.receipt.reason, 'verified_not_compiled')
    const signed = JSON.stringify(run.receipt)
    for (const raw of ['C-1001', 'c-1001', 'Rowan', 'rowan@example.com', '/edit']) assert.ok(!signed.includes(raw), `${raw} in ${signed}`)
})

test('re-review: a RemoteWorkLease holder the server would refuse is refused before any request', async () => {
    let requests = 0
    const fetchImpl = (async () => (requests++, new Response('{}'))) as typeof fetch
    for (const workerId of ['worker one', '-lead', '', 'x'.repeat(129)]) {
        assert.throws(() => new RemoteWorkLease('http://l.test', { workerId, hmacKey: 'k'.repeat(32), fetch: fetchImpl }), LeaseConfigError)
    }
    assert.equal(requests, 0)
    assert.equal(new RemoteWorkLease('http://l.test', { workerId: 'w-1.a:b', hmacKey: 'k'.repeat(32), fetch: fetchImpl }).workerId, 'w-1.a:b')
})

// -- third review (Codex on f4cbe2c5): one regression test per blocker ---------

test('third review #1: a row selector on a shared page is not compiled, loaded or repaired to', async (t) => {
    // One reusable URL lists every record; the agent fills row "alpha". Nothing in the row slug matches a parameter.
    const row = { name: '#row-alpha .name', email: '#row-alpha .email', id: '#row-alpha .id', save: '#row-alpha .save' }
    const rowTargets = Object.values(row)
    const rowAgent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill(row.name, String(p.name))
        await d.fill(row.email, String(p.email))
        await d.fill(row.id, String(p.contact_id))
        await d.submit(row.save)
    })

    // Compiling: Run 1 saves and checks, but nothing is cached.
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.selectors = { ...row }
    const run1 = await autoCompile(rowAgent, options(dir)).run(app.driver(), ROWAN)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    assert.equal(run1.compiled, false)
    assert.match(run1.reason, /not in reusableTargets/)
    assert.equal(await autoCompile(rowAgent, options(dir)).loadProgram(), null)

    // Loading: a program cached while the row selectors were declared stops before any driver call or claim.
    const dir2 = tempDir(t)
    const app2 = new FakeFormApp()
    app2.selectors = { ...row }
    const loose = await autoCompile(rowAgent, options(dir2, { reusableTargets: rowTargets })).run(app2.driver(), ROWAN)
    assert.equal(loose.compiled, true, loose.reason)
    const driver = app2.driver()
    const run2 = await autoCompile(rowAgent, options(dir2)).run(driver, SASHA)
    assert.equal(run2.outcome, 'STOPPED')
    assert.equal(run2.reasonCode, 'step_not_replayable')
    assert.match(run2.reason, /not in reusableTargets/)
    assert.deepEqual(driver.attempts, [])
    assert.equal(await lease(dir2).status('crm', 'c-1002'), null)
    assert.equal(app2.saves.length, 1, 'the first row was not overwritten')

    // Repairing: a proposed selector that is not declared is refused, and nothing is saved.
    const dir3 = tempDir(t)
    const app3 = new FakeFormApp()
    const asked: DriftRepairRequest[] = []
    const compiler = autoCompile(formAgent(), options(dir3, { onDriftRepair: (r) => (asked.push(r), '#row-beta .email') }))
    assert.equal((await compiler.run(app3.driver(), ROWAN)).outcome, 'VERIFIED')
    app3.selectors.email = '#row-beta .email'
    const repaired = await compiler.run(app3.driver(), SASHA)
    assert.equal(repaired.outcome, 'STOPPED')
    assert.equal(asked.length, 1)
    assert.deepEqual(repaired.repaired, [])
    assert.equal(app3.savesFor('C-1002'), 0)
})

test('third review #4/#5: two repairs to one selector stop before Save; a field filled twice is not compiled', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(
        formAgent(),
        options(dir, {
            onDriftRepair: () => '#full-name', // the same answer for both renamed fields
            reusableTargets: [...FORM_TARGETS, '#full-name', '#mail'],
        }),
    )
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    const before = await compiler.loadProgram()
    app.selectors.name = '#full-name'
    app.selectors.email = '#mail'
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(run.reasonCode, 'ambiguous_repair')
    // The first repair ran; a second failed fill in the same run stops before Save.
    assert.deepEqual(run.repaired, [{ stepIndex: 1, from: '#name', to: '#full-name' }])
    assert.equal(run.submits, 0)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(app.saveClicks, 1, 'only Run 1 clicked Save')
    assert.equal((await lease(dir).status('crm', 'c-1002'))?.state, 'RELEASED')
    assert.equal((await compiler.loadProgram())?.sha256, before?.sha256)

    // A trace that writes one field twice would leave one value and one check for two parameters.
    const twice = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.email))
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const twiceApp = new FakeFormApp()
    const once = await autoCompile(twice, options(tempDir(t))).run(twiceApp.driver(), ROWAN)
    assert.equal(once.compiled, false)
    assert.match(once.reason, /filled twice/)
    // Since the fourth review this is refused before Save, not only left uncompiled.
    assert.equal(once.outcome, 'STOPPED')
    assert.equal(twiceApp.saveClicks, 0)
})

test('third review #2/#10: the signed receipt says what happened at Save, whatever the lease does after', async (t) => {
    // The lease commits, then its answer is lost: the record is saved and the receipt must not say blocked.
    {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        const l = lease(dir)
        const ackLost: WorkLease = Object.assign(Object.create(l), {
            commit: async (c: LeaseClaim, note?: string) => {
                await l.commit(c, note)
                throw new LeaseUnavailable('connection reset after the commit')
            },
        })
        const run = await autoCompile(formAgent(), options(dir, { lease: ackLost })).run(app.driver(), ROWAN)
        assert.equal(app.savesFor('C-1001'), 1)
        assert.equal((await l.status('crm', 'c-1001'))?.state, 'COMMITTED')
        assert.equal(run.outcome, 'VERIFIED', run.reason)
        assert.equal(run.receipt.outcome, 'confirmed')
        assert.equal(run.receipt.dispatched, true)
        assert.ok(verifyReceipt(run.receipt, KEYS.publicKeyPem))
    }
    // The commit is lost entirely: still dispatched, and uncertain rather than blocked.
    {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        const l = lease(dir)
        const down: WorkLease = Object.assign(Object.create(l), {
            commit: async () => {
                throw new LeaseUnavailable('lease server down')
            },
        })
        const run = await autoCompile(formAgent(), options(dir, { lease: down })).run(app.driver(), ROWAN)
        assert.equal(app.savesFor('C-1001'), 1)
        assert.equal(run.outcome, 'STOPPED')
        assert.equal(run.receipt.outcome, 'uncertain')
        assert.equal(run.receipt.dispatched, true)
        assert.equal((await l.status('crm', 'c-1001'))?.uncertain, true, 'the item stays held')
        assert.ok(verifyReceipt(run.receipt, KEYS.publicKeyPem))
    }
    // A disabled Save button: nothing left, the lease is released, and the receipt says blocked, not dispatched.
    {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        const driver = app.driver()
        driver.click = async () => {
            throw new SaveNotSent('the Save button is disabled')
        }
        const run = await autoCompile(formAgent(), options(dir)).run(driver, ROWAN)
        assert.equal(app.saves.length, 0)
        assert.equal(run.settle?.outcome, 'RETRY_SAFE')
        assert.equal(run.settle?.dispatched, false)
        assert.equal((await lease(dir).status('crm', 'c-1001'))?.state, 'RELEASED')
        assert.equal(run.receipt.outcome, 'blocked')
        assert.equal(run.receipt.dispatched, false)
        assert.ok(verifyReceipt(run.receipt, KEYS.publicKeyPem))
    }
})

test('third review #10: settling again on a held claim never sends a second save', async (t) => {
    const { l, claim } = claimOn(tempDir(t))
    const c = await claim
    let saves = 0
    const submit = async () => {
        saves += 1
    }
    const first = await settleOnce({ submit, readBack: async () => 'UNKNOWN', lease: l, claim: c, options: FAST })
    assert.equal(first.outcome, 'COMPLETED_UNVERIFIED')
    assert.equal(first.dispatched, true)
    const retry = await settleOnce({ submit, readBack: async () => 'PRESENT', lease: l, claim: c, options: FAST })
    assert.equal(retry.outcome, 'NEEDS_RECONCILE')
    assert.equal(retry.dispatched, false)
    assert.equal(saves, 1)
    assert.equal((await l.status('crm', 'k'))?.state, 'PENDING', 'still held for a person to check')

    // Two calls at once on one clear claim: one save at most.
    const other = claimOn(tempDir(t))
    const c2 = await other.claim
    let sent = 0
    const slow = async () => {
        sent += 1
        await new Promise((resolve) => setTimeout(resolve, 20))
    }
    const both = await Promise.all([0, 1].map(() => settleOnce({ submit: slow, readBack: async () => 'PRESENT', lease: other.l, claim: c2, options: FAST })))
    assert.equal(sent, 1)
    // The loser finds the row reserved (NEEDS_RECONCILE) or already committed (WAIT); it sends nothing.
    const loser2 = both.find((r) => r.outcome !== 'COMMITTED')
    assert.equal(both.filter((r) => r.outcome === 'COMMITTED').length, 1)
    assert.ok(loser2 && ['NEEDS_RECONCILE', 'WAIT'].includes(loser2.outcome) && !loser2.dispatched, loser2?.outcome)
})

test('third review #6: headings, row headers, buttons and accessible labels reach the repair hook masked', () => {
    // "Outpatient" is a common form word, and here it is another record's visit type.
    const html =
        '<table><tr><th>Outpatient</th><td>Rowan</td></tr></table><h2>Outpatient</h2><button>Outpatient</button>' +
        '<label>Outpatient<input id="visit" aria-label="Outpatient" placeholder="Outpatient"></label>' +
        '<caption>Outpatient</caption><button>Save</button>'
    const masked = maskHtmlForRepair(html, [], { staticLabels: ['Save'] })
    assert.ok(!/outpatient/i.test(masked.html.replace(/SYM_[0-9A-F]{8}/g, 'SYM')), masked.html)
    assert.match(masked.html, /<th>SYM_[0-9A-F]{8}<\/th>/)
    assert.match(masked.html, /aria-label="SYM_[0-9A-F]{8}" placeholder="SYM_[0-9A-F]{8}"/)
    assert.match(masked.html, /<button>Save<\/button>/, 'a declared static label stays readable')
    assert.equal(masked.unmask(masked.html), html)
    // A declared label that holds a value of the run is masked anyway.
    assert.ok(!maskHtmlForRepair('<h2>Rowan</h2>', ['Rowan'], { staticLabels: ['Rowan'] }).html.includes('Rowan'))
})

test('third review #7: a record code in a parameter name or the first URL is never sent; trusted config is', () => {
    const staged: StagedCard = {
        workflowId: 'new-contact',
        app: 'crm',
        itemKey: 'k',
        commitTarget: '#save',
        fields: { '#name': 'Rowan Vale', '#note': 'hello' },
        bindings: { '#name': 'rec_A77Q', '#note': 'note' },
        // The record code exists only in a parameter name and in the first page's host.
        params: { rec_A77Q: 'Rowan Vale', note: 'hello' },
        steps: [{ op: 'goto', target: 'https://a77q.portal.example/new', value: null, param: null, check: false }],
    }
    const card = zeroPhiPrepareCard(staged, 'ac_fixed')
    assert.ok(!/a77q/i.test(JSON.stringify(card)), JSON.stringify(card))
    assert.deepEqual(card.staged_bindings, { 0: '$param_2', 1: '$param_1' })
    assert.equal(card.portal_origin, 'app')

    const trusted = zeroPhiPrepareCard(staged, 'ac_fixed', { paramNames: ['note'], portalOrigin: 'https://portal.example/x' })
    assert.deepEqual(trusted.staged_bindings, { 0: '$param_2', 1: '$note' })
    assert.equal(trusted.portal_origin, 'https://portal.example')
})

test('third review #11: a program that cannot be cached still returns the confirmed receipt', async (t) => {
    // Run 1: the programs directory is readable but not writable; the lease lives elsewhere.
    {
        const dir = tempDir(t)
        const programs = join(dir, 'programs')
        mkdirSync(programs)
        chmodSync(programs, 0o555)
        const l = new FileWorkLease(join(tempDir(t), 'lease'))
        const app = new FakeFormApp()
        const run = await autoCompile(formAgent(), options(dir, { lease: l })).run(app.driver(), ROWAN)
        assert.equal(app.savesFor('C-1001'), 1)
        assert.equal((await l.status('crm', 'c-1001'))?.state, 'COMMITTED')
        assert.equal(run.outcome, 'VERIFIED', run.reason)
        assert.equal(run.reasonCode, 'verified_cache_failed')
        assert.equal(run.compiled, false)
        assert.equal(run.programPath, null)
        assert.equal(run.receipt.outcome, 'confirmed')
        assert.ok(verifyReceipt(run.receipt, KEYS.publicKeyPem))
    }
    // A repaired replay whose program can't be written back.
    {
        const dir = tempDir(t)
        const app = new FakeFormApp()
        app.reopenKeys = 'params'
        const compiler = autoCompile(
            formAgent(),
            options(dir, { onDriftRepair: () => '#email-address', reusableTargets: [...FORM_TARGETS, '#email-address'] }),
        )
        assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
        const before = await compiler.loadProgram()
        Object.assign(compiler, {
            saveProgram: async () => {
                throw Object.assign(new Error('permission denied'), { code: 'EACCES' })
            },
        })
        app.selectors.email = '#email-address'
        const run = await compiler.run(app.driver(), SASHA)
        assert.equal(app.savesFor('C-1002'), 1)
        assert.equal((await lease(dir).status('crm', 'c-1002'))?.state, 'COMMITTED')
        assert.equal(run.outcome, 'VERIFIED', run.reason)
        assert.equal(run.reasonCode, 'verified_repair_cache_failed')
        assert.equal(run.receipt.outcome, 'confirmed')
        assert.equal((await compiler.loadProgram())?.sha256, before?.sha256, 'the old program stays cached')
    }
})

// -- fourth review -------------------------------------------------------------

test('fourth review #1: two repaired fields that trade places stop before Save', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    // The swap the review found: each renamed field is repaired to the other's new selector.
    const swap: Record<string, string> = { '#name': '#mail', '#email': '#full-name' }
    const compiler = autoCompile(
        formAgent(),
        options(dir, {
            onDriftRepair: (r) => swap[r.target.replace(/SYM_[0-9A-F]{8}/g, '')] ?? swap[r.target] ?? null,
            repairLabels: ['Name', 'Email'],
            reusableTargets: [...FORM_TARGETS, '#full-name', '#mail'],
        }),
    )
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    const before = await compiler.loadProgram()
    app.selectors.name = '#full-name'
    app.selectors.email = '#mail'
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(run.reasonCode, 'ambiguous_repair')
    assert.equal(run.repaired.length, 1)
    assert.equal(run.submits, 0)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(app.saveClicks, 1, 'only Run 1 clicked Save')
    assert.equal(app.savesFor('C-1002'), 0)
    assert.equal((await compiler.loadProgram())?.sha256, before?.sha256)
})

test('fourth review #1: a repaired field is checked under its parameter, never under the selector the repair proposed', async (t) => {
    // A reopen that follows the page's current selectors agrees with any repair, so it can't confirm one.
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(
        formAgent(),
        options(dir, { onDriftRepair: () => '#email-address', reusableTargets: [...FORM_TARGETS, '#email-address'] }),
    )
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    const before = await compiler.loadProgram()
    app.selectors.email = '#email-address'
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.match(run.reason, /reopened:#email is not in the record \(looked for email\)/)
    assert.notEqual(run.receipt.outcome, 'confirmed')
    assert.equal((await lease(dir).status('crm', 'c-1002'))?.uncertain, true, 'held for a person to check')
    assert.equal((await compiler.loadProgram())?.sha256, before?.sha256, 'the guess is not cached')

    // Nor can a read keyed by the program's old selector: once the repair was cached, the next replay
    // would look for the new selector and never match, so only the parameter confirms a repair.
    const fixedKeys = app.driver()
    fixedKeys.reopenText = (p) => {
        const r = app.saves.filter((x) => x.id === String(p.contact_id)).pop()
        return r ? { '#name': r.name ?? '', '#email': r.email ?? '', '#contact-id': r.id ?? '' } : null
    }
    const old = await compiler.run(fixedKeys, { name: 'Jordan Pike', email: 'jordan@example.com', contact_id: 'C-1003' })
    assert.equal(old.outcome, 'STOPPED', old.reason)
    assert.equal((await compiler.loadProgram())?.sha256, before?.sha256)

    // The same repair, checked against a record keyed by parameter (an API read in the caller's code).
    const dir2 = tempDir(t)
    const app2 = new FakeFormApp()
    app2.reopenKeys = 'params'
    const compiler2 = autoCompile(
        formAgent(),
        options(dir2, { onDriftRepair: () => '#email-address', reusableTargets: [...FORM_TARGETS, '#email-address'] }),
    )
    assert.equal((await compiler2.run(app2.driver(), ROWAN)).outcome, 'VERIFIED')
    app2.selectors.email = '#email-address'
    const ok = await compiler2.run(app2.driver(), SASHA)
    assert.equal(ok.outcome, 'VERIFIED', ok.reason)
    assert.equal(ok.receipt.outcome, 'confirmed')
    // A repair that sends the email into another control bound to the name is refuted by the same record.
    const dir3 = tempDir(t)
    const app3 = new FakeFormApp()
    app3.reopenKeys = 'params'
    app3.fieldAliases['#display-name'] = 'name'
    const misrouted = autoCompile(
        formAgent(),
        options(dir3, { onDriftRepair: () => '#display-name', reusableTargets: [...FORM_TARGETS, '#display-name'] }),
    )
    assert.equal((await misrouted.run(app3.driver(), ROWAN)).outcome, 'VERIFIED')
    const kept = await misrouted.loadProgram()
    app3.selectors.email = '#mail'
    const bad = await misrouted.run(app3.driver(), SASHA)
    assert.equal(bad.outcome, 'STOPPED', bad.reason)
    assert.match(bad.reason, /reopened:#email holds a different value/)
    assert.equal(bad.receipt.outcome, 'refuted')
    assert.equal((await misrouted.loadProgram())?.sha256, kept?.sha256)
})

test('fourth review #1: a Run 1 that fills one field with two different values is refused before Save', async (t) => {
    const app = new FakeFormApp()
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    let cards = 0
    const run = await autoCompile(agent, options(tempDir(t), { onBeforeCommit: () => (cards++, true) })).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(run.reasonCode, 'save_refused')
    assert.match(run.reason, /#email was filled twice with different values/)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(cards, 0, 'no card for a save whose first value would be lost')
    assert.equal(app.saveClicks, 0)
})

test('fourth review #2: a click that picks a record (a row Edit button) is not compiled or replayed unless reusable', async (t) => {
    const app = new FakeFormApp()
    app.tab = '#recent li:first-child .edit'
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.click('#recent li:first-child .edit')
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const safe = { safeClickTargets: ['#recent li:first-child .edit'] }
    const run1 = await autoCompile(agent, options(tempDir(t), safe)).run(app.driver(), ROWAN)
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    assert.equal(run1.compiled, false)
    assert.match(run1.reason, /not in reusableTargets, so a replay could open Run 1's record for editing/)

    // A program cached while the click was declared reusable stops before anything once it no longer is.
    const dir = tempDir(t)
    const loose = { ...safe, reusableTargets: [...FORM_TARGETS, '#recent li:first-child .edit'] }
    assert.equal((await autoCompile(agent, options(dir, loose)).run(app.driver(), ROWAN)).compiled, true)
    const driver = app.driver()
    const run2 = await autoCompile(agent, options(dir, safe)).run(driver, SASHA)
    assert.equal(run2.outcome, 'STOPPED')
    assert.equal(run2.reasonCode, 'step_not_replayable')
    assert.deepEqual(driver.attempts, [])
    assert.equal(await lease(dir).status('crm', 'c-1002'), null)
})

test('fourth review #3: a failed lease note after a refuted save still returns the signed refuted receipt', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const l = lease(dir)
    const flaky: WorkLease = Object.assign(Object.create(l), {
        markUncertain: async (c: LeaseClaim, note?: string) => {
            if (note === 'readback_refuted') throw new Error('disk full')
            return l.markUncertain(c, note)
        },
    })
    const compiler = autoCompile(formAgent(), options(dir, { lease: flaky }))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    app.dropField = 'email'
    const run = await compiler.run(app.driver(), SASHA)
    assert.equal(app.savesFor('C-1002'), 1)
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(run.mode, 'warm')
    assert.equal(run.receipt.outcome, 'refuted')
    assert.equal(run.receipt.dispatched, true)
    assert.ok(verifyReceipt(run.receipt, KEYS.publicKeyPem))
    const row = await l.status('crm', 'c-1002')
    assert.equal(row?.state, 'PENDING')
    assert.equal(row?.uncertain, true, 'still held for a person to check')
})

test('fourth review #4: the save is reserved by one lease operation, across module copies and stores', async (t) => {
    // Two copies of the module (two bundles, two processes) sharing one claim: one save at most.
    const copy = (await import(`../src/settle.js?copy=${Date.now()}`)) as { settleOnce: typeof settleOnce }
    assert.notEqual(copy.settleOnce, settleOnce)
    const dir = tempDir(t)
    const a = new FileWorkLease(dir, { workerId: 'w1' })
    const b = new FileWorkLease(dir, { workerId: 'w1' })
    const c = await a.claim('crm', 'k')
    let sent = 0
    const slow = async () => {
        sent += 1
        await new Promise((resolve) => setTimeout(resolve, 20))
    }
    const outcomes = await Promise.all([
        settleOnce({ submit: slow, readBack: async () => 'PRESENT', lease: a, claim: c, options: FAST }),
        copy.settleOnce({ submit: slow, readBack: async () => 'PRESENT', lease: b, claim: c, options: FAST }),
    ])
    assert.equal(sent, 1)
    assert.equal(outcomes.filter((r) => r.outcome === 'COMMITTED').length, 1)
    const loser = outcomes.find((r) => r.outcome !== 'COMMITTED')
    assert.ok(loser && ['NEEDS_RECONCILE', 'WAIT'].includes(loser.outcome) && !loser.dispatched, loser?.outcome)

    // Two independent stores with the same worker and item: each has its own claim, and each saves once.
    const one = new FileWorkLease(tempDir(t), { workerId: 'w1' })
    const two = new FileWorkLease(tempDir(t), { workerId: 'w1' })
    const [c1, c2] = await Promise.all([one.claim('crm', 'k'), two.claim('crm', 'k')])
    assert.deepEqual([c1.fence, c2.fence], [1, 1])
    const both = await Promise.all([
        settleOnce({ submit: slow, readBack: async () => 'PRESENT', lease: one, claim: c1, options: FAST }),
        settleOnce({ submit: slow, readBack: async () => 'PRESENT', lease: two, claim: c2, options: FAST }),
    ])
    assert.deepEqual(both.map((r) => r.outcome), ['COMMITTED', 'COMMITTED'])
    assert.equal((await two.status('crm', 'k'))?.state, 'COMMITTED', 'no row left pending')

    // reserve is clear-to-in-flight only; markUncertain stays a note on a row already in doubt.
    const l = new FileWorkLease(tempDir(t))
    const held = await l.claim('crm', 'k')
    assert.equal(await l.reserve(held, 'submit_in_flight'), true)
    assert.equal(await l.reserve(held, 'submit_in_flight'), false)
    assert.equal(await l.markUncertain(held, 'settling'), true)
})

test('fourth review #4: RemoteWorkLease reserves with its own verb; a server without it gets no save', async (t) => {
    const { server, seen } = leaseServer()
    const url = await listen(server)
    t.after(() => close(server))
    const remote = (fetchImpl?: typeof fetch) => new RemoteWorkLease(url, { hmacKey: 'test-lease-hmac-key-0123456789', fetch: fetchImpl })
    const r = remote()
    const c = await r.claim('crm', 'c-1001')
    assert.equal(await r.reserve(c, 'submit_in_flight'), true)
    assert.equal(await r.reserve(c, 'submit_in_flight'), false, 'the server refuses a second reservation')
    assert.ok(seen.some((q) => q.verb === 'reserve'))

    // An older server answers 404 for the verb: the reservation fails and nothing is sent.
    const old = remote(async (input, init) =>
        String(input).endsWith('/reserve') ? new Response(JSON.stringify({ error: 'not found' }), { status: 404 }) : fetch(input, init),
    )
    const c2 = await old.claim('crm', 'c-1002')
    let sent = 0
    const result = await settleOnce({
        submit: async () => {
            sent += 1
        },
        readBack: async () => 'PRESENT',
        lease: old,
        claim: c2,
        options: FAST,
    })
    assert.equal(sent, 0)
    assert.equal(result.outcome, 'WAIT')
    assert.equal(result.dispatched, false)
})

test('fourth review #5: the repair hook gets a parameter slot, a fixed error code, and no data in a row class', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.reopenKeys = 'params'
    const seen: DriftRepairRequest[] = []
    const compiler = autoCompile(
        formAgent(),
        options(dir, { onDriftRepair: (r) => (seen.push(r), '#email-address'), reusableTargets: [...FORM_TARGETS, '#email-address'] }),
    )
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    app.selectors.email = '#email-address'
    const driver = app.driver()
    const fill = driver.fill.bind(driver)
    driver.fill = (target: string, value: string) => {
        if (target === '#email') throw new TimeoutError("waiting for locator('#email') in the outpatient row")
        return fill(target, value)
    }
    driver.html = () =>
        '<ul><li class="visit-outpatient" id="row-outpatient">x</li></ul>' +
        '<form><label>Email<input id="email-address" class="email-field"></label></form>'
    const run = await compiler.run(driver, SASHA)
    assert.equal(run.outcome, 'VERIFIED', run.reason)
    const req = seen[0] as DriftRepairRequest
    // Sorted names: contact_id, email, name.
    assert.equal(req.param, 'param_2')
    assert.equal(req.error, 'selector_not_found')
    assert.ok(!/outpatient/i.test(JSON.stringify(req).replace(/SYM_[0-9A-F]{8}/g, 'SYM')), JSON.stringify(req))
    // A declared id stays readable, so the agent can still find the field; the undeclared class goes whole.
    assert.match(req.maskedHtml, /<input id="email-address" class="SYM_[0-9A-F]{8}">/)

    // A name the caller declares is sent as it is.
    const dir2 = tempDir(t)
    const app2 = new FakeFormApp()
    app2.reopenKeys = 'params'
    const named: DriftRepairRequest[] = []
    const compiler2 = autoCompile(
        formAgent(),
        options(dir2, {
            onDriftRepair: (r) => (named.push(r), '#email-address'),
            repairParamNames: ['email'],
            reusableTargets: [...FORM_TARGETS, '#email-address'],
        }),
    )
    assert.equal((await compiler2.run(app2.driver(), ROWAN)).outcome, 'VERIFIED')
    app2.selectors.email = '#email-address'
    assert.equal((await compiler2.run(app2.driver(), SASHA)).outcome, 'VERIFIED')
    assert.equal(named[0]?.param, 'email')
    assert.equal(named[0]?.error, 'selector_not_found')
})

test('fourth review: generated approval bindings never share a name with a declared one', () => {
    const card = zeroPhiPrepareCard(
        {
            workflowId: 'w',
            app: 'crm',
            itemKey: 'k',
            commitTarget: '#save',
            fields: { '#a': 'x1', '#b': 'y2' },
            bindings: { '#a': 'alpha', '#b': 'param_1' },
            params: { alpha: 'x1', param_1: 'y2' },
            steps: [],
        },
        'ac_fixed',
        { paramNames: ['param_1'] },
    )
    const bindings = Object.values(card.staged_bindings)
    assert.equal(new Set(bindings).size, 2, JSON.stringify(bindings))
    assert.deepEqual(bindings, ['$param_1', '$param_2'])
    // An ordinary declared name is still sent as it is.
    const plain = zeroPhiPrepareCard(
        { workflowId: 'w', app: 'crm', itemKey: 'k', commitTarget: '#save', fields: { '#a': 'x1' }, bindings: { '#a': 'alpha' }, params: { alpha: 'x1' }, steps: [] },
        'ac_fixed',
        { paramNames: ['alpha'] },
    )
    assert.deepEqual(Object.values(plain.staged_bindings), ['$alpha'])
})

test('fourth review: the shipped Playwright example replays Run 2 with 0 agent calls', (t) => {
    const example = fileURLToPath(new URL('../examples/playwright.js', import.meta.url))
    const out = spawnSync(process.execPath, [example], { encoding: 'utf8', timeout: 120_000 })
    if (out.status !== 0 && !process.env.CI && /Executable doesn't exist|browserType\.launch/.test(out.stderr)) {
        t.skip('no Playwright Chromium')
        return
    }
    assert.equal(out.status, 0, out.stderr)
    const lines = out.stdout.trim().split('\n')
    assert.match(lines[0] ?? '', /^C-1001: VERIFIED \(cold\), agent calls 1, saves 1, receipt confirmed \(reopened\), signature verifies$/)
    assert.match(lines[1] ?? '', /^C-1002: VERIFIED \(warm\), agent calls 0, saves 1, receipt confirmed \(reopened\), signature verifies$/)
    assert.match(lines[2] ?? '', /^C-1002: DUPLICATE_SKIPPED \(warm\), agent calls 0, saves 0, receipt blocked \(unchecked\), signature verifies$/)
    assert.equal(lines[3], 'the app saved 2 contacts')
})

// -- fifth review (of ec472bc7) ------------------------------------------------

/**
 * A form whose controls can move between records: `controls` maps each
 * selector to the stored field it writes. `reopenText` answers like the
 * review's read-back: a parameter key for each stored field named like a
 * parameter, and a key for each current selector.
 */
function movableForm() {
    const form = {
        controls: { '#name': 'name', '#email': 'email', '#contact-id': 'contact_id' } as Record<string, string>,
        saves: [] as Record<string, string>[],
        /** A stored field the store drops on save. */
        drop: null as string | null,
        saveClicks: 0,
        repairAsks: 0,
        driver() {
            let fields: Record<string, string> = {}
            let page = 'blank'
            return {
                goto: () => {
                    page = 'form'
                    fields = {}
                },
                fill: (target: string, value: string) => {
                    const field = form.controls[target]
                    if (page !== 'form' || field === undefined) throw new TimeoutError(`waiting for locator('${target}')`)
                    fields[field] = value
                },
                click: (target: string) => {
                    if (page !== 'form' || target !== '#save') throw new TimeoutError(`waiting for locator('${target}')`)
                    form.saveClicks += 1
                    const stored = { ...fields }
                    if (form.drop) delete stored[form.drop]
                    form.saves.push(stored)
                    page = 'saved'
                },
                screenText: () => (page === 'saved' ? `Saved. ${Object.values(form.saves.at(-1) ?? {}).join(' ')}` : 'New contact'),
                html: () => {
                    form.repairAsks += 1
                    return `<form>${Object.keys(form.controls)
                        .map((s) => `<input id="${s.slice(1)}">`)
                        .join('')}<button id="save">Save</button></form>`
                },
                reopenText: (p: Record<string, string | number | boolean>) => {
                    const r = form.saves.filter((x) => x.contact_id === String(p.contact_id)).pop()
                    if (!r) return null
                    const out: Record<string, string> = {}
                    for (const k of ['name', 'email', 'contact_id']) if (k in r) out[k] = r[k] as string
                    for (const [sel, field] of Object.entries(form.controls)) out[sel] = r[field] ?? ''
                    return out
                },
            }
        },
    }
    return form
}

test('fifth review #1: a cached repair is checked under its parameter on every later replay', async (t) => {
    const dir = tempDir(t)
    const form = movableForm()
    const targets = [...FORM_TARGETS, '#email-address']
    const compiler = autoCompile(formAgent(), options(dir, { onDriftRepair: () => '#email-address', reusableTargets: targets }))
    assert.equal((await compiler.run(form.driver(), ROWAN)).outcome, 'VERIFIED')
    // The email field moves; the repair is right, and the record shows it under `email`.
    delete form.controls['#email']
    form.controls['#email-address'] = 'email'
    const repaired = await compiler.run(form.driver(), SASHA)
    assert.equal(repaired.outcome, 'VERIFIED', repaired.reason)
    const cached = await compiler.loadProgram()
    assert.equal(cached?.steps[2]?.target, '#email-address')
    assert.equal(cached?.steps[2]?.repaired, true, 'the program remembers the selector came from a repair')
    assert.equal(cached?.steps[1]?.repaired, undefined, 'and writes nothing for the other steps')
    // On the next record the same selector writes the display name: the email lands in a name field,
    // and the record has no `email`. The selector key shows the email, so it would agree with the guess.
    form.controls['#email-address'] = 'display_name'
    const jordan = { name: 'Jordan Pike', email: 'jordan@example.com', contact_id: 'C-1003' }
    const run = await compiler.run(form.driver(), jordan)
    assert.equal(form.saves.at(-1)?.display_name, jordan.email)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.match(run.reason, /reopened:#email-address is not in the record \(looked for email\)/)
    assert.notEqual(run.receipt.outcome, 'confirmed')
    assert.equal((await lease(dir).status('crm', 'c-1003'))?.state, 'PENDING', 'the lease is not committed')
})

test('fifth review #1: one parameter typed into two fields is refused before Save, and a cached one stops on load', async (t) => {
    const dir = tempDir(t)
    const form = movableForm()
    form.controls['#display-name'] = 'display_name'
    form.drop = 'display_name' // the store keeps one of the two
    const targets = [...FORM_TARGETS, '#display-name']
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#display-name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const cold = await autoCompile(agent, options(dir, { reusableTargets: targets })).run(form.driver(), ROWAN)
    assert.equal(cold.outcome, 'STOPPED', cold.reason)
    assert.match(cold.reason, /#name and #display-name both hold name/)
    assert.equal(cold.submits, 0)
    assert.equal(cold.receipt.outcome, 'blocked')
    assert.equal(form.saveClicks, 0)

    // A program written elsewhere with the same binding stops before anything is done.
    const dir2 = tempDir(t)
    const plain = autoCompile(formAgent(), options(dir2, { reusableTargets: targets }))
    assert.equal((await plain.run(movableForm().driver(), ROWAN)).outcome, 'VERIFIED')
    const program = (await plain.loadProgram()) as CompiledProgram
    const steps = [...program.steps]
    steps.splice(2, 0, { op: 'fill', target: '#display-name', value: null, param: 'name', check: true })
    const { sha256: _old, ...body } = { ...program, steps }
    writeFileSync(plain.programPath, JSON.stringify({ ...body, sha256: sha256Hex(canonicalJson(body)) }))
    const warmForm = movableForm()
    warmForm.controls['#display-name'] = 'display_name'
    const warm = await plain.run(warmForm.driver(), SASHA)
    assert.equal(warm.outcome, 'STOPPED', warm.reason)
    assert.equal(warm.reasonCode, 'step_not_replayable')
    assert.match(warm.reason, /name is typed into two fields/)
    assert.equal(warmForm.saveClicks, 0)
})

test('fifth review #1: with requireReopen: false a drifted field is never repaired; the run stops before Save', async (t) => {
    const dir = tempDir(t)
    const form = movableForm()
    const asked: DriftRepairRequest[] = []
    const compiler = autoCompile(
        formAgent(),
        options(dir, {
            requireReopen: false,
            onDriftRepair: (r) => (asked.push(r), '#other-name'),
            reusableTargets: [...FORM_TARGETS, '#other-name'],
        }),
    )
    const screenOnly = () => {
        const d: Partial<ReturnType<typeof form.driver>> = form.driver()
        delete d.reopenText
        return d as Parameters<typeof compiler.run>[0]
    }
    assert.equal((await compiler.run(screenOnly(), ROWAN)).outcome, 'VERIFIED')
    const before = await compiler.loadProgram()
    // The replacement control stores into the name field; the success screen would still show the email.
    delete form.controls['#email']
    form.controls['#other-name'] = 'name'
    const run = await compiler.run(screenOnly(), SASHA)
    assert.equal(run.outcome, 'STOPPED', run.reason)
    assert.equal(run.reasonCode, 'repair_unverifiable')
    assert.equal(asked.length, 0, 'the hook is not asked')
    assert.equal(run.submits, 0)
    assert.equal(run.receipt.outcome, 'blocked')
    assert.equal(form.saveClicks, 1, 'only Run 1 saved')
    assert.equal((await compiler.loadProgram())?.sha256, before?.sha256)
})

test("fifth review #4: RemoteWorkLease.reserve sends openadapt-cloud#631's body; a server without the route is reported as such", async (t) => {
    const { server, seen } = leaseServer()
    const url = await listen(server)
    t.after(() => close(server))
    const make = (fetchImpl?: typeof fetch) => new RemoteWorkLease(url, { hmacKey: 'test-lease-hmac-key-0123456789', fetch: fetchImpl })
    const r = make()
    const c = await r.claim('crm', 'c-1001')
    assert.equal(await r.reserve(c, 'submit_in_flight'), true)
    // handleReserve in openadapt-cloud's workLeaseRoutes.ts reads parseHandle (app, item_key, holder, fence) and note.
    const body = seen.find((q) => q.verb === 'reserve')?.body as Record<string, unknown>
    assert.deepEqual(Object.keys(body).sort(), ['app', 'fence', 'holder', 'item_key', 'note'])
    assert.equal(body.fence, c.fence)
    assert.equal(body.note, 'submit_in_flight')
    // The second reservation is refused with the cloud's reason, and reads as false.
    assert.equal(await r.reserve(c, 'submit_in_flight'), false)

    // A server without the route: Next.js answers 404 with a page, not a lease answer.
    const old = make(async (input, init) =>
        String(input).endsWith('/reserve') ? new Response('<!doctype html><h1>404</h1>', { status: 404 }) : fetch(input, init),
    )
    const c2 = await old.claim('crm', 'c-1002')
    await assert.rejects(old.reserve(c2), (err: Error) => err instanceof LeaseUnavailable && /404/.test(err.message))
    const jsonOld = make(async (input, init) =>
        String(input).endsWith('/reserve') ? new Response(JSON.stringify({ error: 'not found' }), { status: 404 }) : fetch(input, init),
    )
    const c3 = await jsonOld.claim('crm', 'c-1003')
    await assert.rejects(jsonOld.reserve(c3), /this server has no reserve route/)
    let sent = 0
    const result = await settleOnce({
        submit: async () => {
            sent += 1
        },
        readBack: async () => 'PRESENT',
        lease: jsonOld,
        claim: c3,
        options: FAST,
    })
    assert.equal(sent, 0)
    assert.equal(result.outcome, 'WAIT')
    assert.match(result.reason, /this server has no reserve route \(openadapt-cloud serves it from openadapt-cloud#631\)\); nothing was sent/)
})

test('fifth review #5: a form control\'s class, id or data name built from another record never reaches the hook', async (t) => {
    const html =
        '<form><input class="visit-outpatient" id="visit-outpatient-17" name="outpatient" data-outpatient="1">' +
        '<label for="outpatient-17">Email<input id="email" class="field"></label></form>'
    const masked = maskHtmlForRepair(html, [], { staticLabels: ['Email'], staticSelectors: ['#email', '#save'] })
    assert.ok(!/outpatient|visit|17/i.test(masked.html.replace(/SYM_[0-9A-F]{8}/g, 'SYM')), masked.html)
    assert.match(masked.html, /<input id="email" class="SYM_[0-9A-F]{8}">/, 'only declared selector words stay readable')
    assert.equal(masked.unmask(masked.html), html)
    assert.equal(maskHtmlForRepair('<input id="email">', ['email']).html.includes('email'), false, 'a value word is masked even if declared')

    // End to end: the run sends no word of a control rendered for another record.
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.reopenKeys = 'params'
    const seen: DriftRepairRequest[] = []
    const compiler = autoCompile(
        formAgent(),
        options(dir, { onDriftRepair: (r) => (seen.push(r), '#email-address'), reusableTargets: [...FORM_TARGETS, '#email-address'] }),
    )
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    app.selectors.email = '#email-address'
    const driver = app.driver()
    driver.html = () => '<form><select class="visit-outpatient" id="visit-outpatient"></select><input id="email-address"></form>'
    assert.equal((await compiler.run(driver, SASHA)).outcome, 'VERIFIED')
    const req = seen[0] as DriftRepairRequest
    assert.ok(!/outpatient|visit/i.test(JSON.stringify(req).replace(/SYM_[0-9A-F]{8}/g, 'SYM')), JSON.stringify(req))
    assert.match(req.maskedHtml, /<input id="email-address">/)
})

test('fifth review: an emptied field bound by fieldParams is checked under its parameter and compiled with it', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.reopenKeys = 'params'
    const blank = { ...ROWAN, email: '' }
    // Without a binding the empty fill is looked up by selector only, which a parameter-keyed record lacks.
    const unbound = await autoCompile(formAgent(), options(tempDir(t))).run(app.driver(), blank)
    assert.equal(unbound.outcome, 'STOPPED')
    assert.match(unbound.reason, /#email is not in the record \(looked for #email\)/)

    const compiler = autoCompile(formAgent(), options(dir, { fieldParams: { '#email': 'email' } }))
    const run = await compiler.run(app.driver(), { ...blank, contact_id: 'C-1005' })
    assert.equal(run.outcome, 'VERIFIED', run.reason)
    assert.equal(run.receipt.outcome, 'confirmed')
    assert.equal(run.compiled, true, run.reason)
    assert.deepEqual((await compiler.loadProgram())?.steps[2], { op: 'fill', target: '#email', value: null, param: 'email', check: true })
    // The next record has an email: the program types it.
    const next = await compiler.run(app.driver(), SASHA)
    assert.equal(next.outcome, 'VERIFIED', next.reason)
    assert.equal(app.saves.at(-1)?.email, SASHA.email)

    // A binding the run contradicts is refused before Save.
    const wrong = await autoCompile(formAgent(), options(tempDir(t), { fieldParams: { '#email': 'name' } })).run(app.driver(), {
        ...ROWAN,
        contact_id: 'C-1006',
    })
    assert.equal(wrong.outcome, 'STOPPED')
    assert.match(wrong.reason, /fieldParams binds #email to name, but it was filled with another value/)
    assert.equal(wrong.submits, 0)
})

test('fifth review: a lost commit answer is checked against the fenced row, so a landed commit is confirmed', async (t) => {
    const { server, rows } = leaseServer()
    const url = await listen(server)
    t.after(() => close(server))
    // The server commits, then the answer is lost on the way back.
    const dropCommitAnswer: typeof fetch = async (input, init) => {
        const resp = await fetch(input, init)
        if (String(input).endsWith('/commit')) {
            await resp.text()
            throw new TypeError('fetch failed: socket hang up')
        }
        return resp
    }
    const remote = new RemoteWorkLease(url, { hmacKey: 'test-lease-hmac-key-0123456789', fetch: dropCommitAnswer })
    const c = await remote.claim('crm', 'c-0')
    await assert.rejects(remote.commit(c), LeaseUnavailable, 'a lost answer is not a refusal')
    const fivexx = new RemoteWorkLease(url, {
        hmacKey: 'test-lease-hmac-key-0123456789',
        fetch: async (input, init) => (String(input).endsWith('/commit') ? new Response('bad gateway', { status: 502 }) : fetch(input, init)),
    })
    await assert.rejects(fivexx.commit(await fivexx.claim('crm', 'c-00')), LeaseUnavailable)

    const dir = tempDir(t)
    const app = new FakeFormApp()
    const run = await autoCompile(formAgent(), options(dir, { lease: remote })).run(app.driver(), ROWAN)
    assert.equal(run.outcome, 'VERIFIED', run.reason)
    assert.equal(run.settle?.outcome, 'COMMITTED')
    assert.equal(run.settle?.leaseCommitted, true)
    assert.equal(run.receipt.outcome, 'confirmed')
    assert.ok([...rows.values()].some((r) => r.state === 'COMMITTED' && r.holder === remote.workerId))
})

test('sixth review #1: a cached program with a repaired field stops before typing when requireReopen is false', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.reopenKeys = 'params'
    const compiler = autoCompile(
        formAgent(),
        options(dir, {
            onDriftRepair: () => '#email-address',
            reusableTargets: [...FORM_TARGETS, '#email-address'],
        }),
    )
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    app.selectors.email = '#email-address'
    const repaired = await compiler.run(app.driver(), SASHA)
    assert.equal(repaired.outcome, 'VERIFIED', repaired.reason)
    assert.equal(repaired.repaired.length, 1)

    // Switching back to screen-only mode must refuse the cached repaired program before Save.
    const screenCompiler = autoCompile(
        formAgent(),
        options(dir, { requireReopen: false, reusableTargets: [...FORM_TARGETS, '#email-address'] }),
    )
    const screenDriver = () => {
        const d: Partial<ReturnType<typeof app.driver>> = app.driver()
        delete d.reopenText
        return d as Parameters<typeof screenCompiler.run>[0]
    }
    const blocked = await screenCompiler.run(screenDriver(), { ...SASHA, contact_id: 'C-1099', email: 'third@example.com' })
    assert.equal(blocked.outcome, 'STOPPED', blocked.reason)
    assert.equal(blocked.reasonCode, 'repair_unverifiable')
    assert.equal(blocked.submits, 0)
    assert.equal(blocked.receipt.outcome, 'blocked')
    assert.equal(app.saves.length, 2, 'no third save occurs under requireReopen: false')
})

test('sixth review #2: a version 1 program file written before repairs were marked is refused before typing', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    const compiler = autoCompile(formAgent(), options(dir))
    assert.equal((await compiler.run(app.driver(), ROWAN)).outcome, 'VERIFIED')
    const current = (await compiler.loadProgram()) as CompiledProgram
    // Downgrade schema to version 1 without the `repaired` marker, matching the prior SDK head.
    const { sha256: _old, ...body } = {
        ...current,
        schema: 'openadapt.auto_compile.program/v1',
        steps: current.steps.map((s) => {
            const copy = { ...s }
            delete copy.repaired
            return copy
        }),
    }
    writeFileSync(compiler.programPath, JSON.stringify({ ...body, sha256: sha256Hex(canonicalJson(body)) }))
    const warm = await compiler.run(app.driver(), SASHA)
    assert.equal(warm.outcome, 'STOPPED', warm.reason)
    assert.equal(warm.submits, 0)
    assert.equal(warm.receipt.outcome, 'blocked')
    assert.equal(app.saves.length, 1, 'v1 cache is refused without saving')
})

test('sixth review #3: another record visit type in a control class or id never leaks even when an attribute word is declared elsewhere', () => {
    const html =
        '<form>' +
        '<input id="email" class="email-outpatient" name="outpatient" data-visit="outpatient">' +
        '<input id="outpatient-email" class="field">' +
        '<label for="outpatient-email">Email</label>' +
        '</form>'
    const masked = maskHtmlForRepair(html, [], {
        staticLabels: ['Email'],
        staticSelectors: ['#email', '#save'],
    })
    const stripped = masked.html.replace(/SYM_[0-9A-F]{8}/g, 'SYM')
    assert.ok(!/outpatient|visit/i.test(stripped), masked.html)
    assert.equal(masked.unmask(masked.html), html)
})

test('sixth review #4: two parameters with identical values keep distinct slots on the sign-off card via card.bindings', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.selectors.email = '#contact-name'
    const seenCards: StagedCard[] = []
    const agent = agentWith(async (d, p) => {
        await d.goto('http://app.test/contacts/new')
        await d.fill('#name', String(p.name))
        await d.fill('#contact-name', String(p.contact_name))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    })
    const compiler = autoCompile(
        agent,
        options(dir, {
            reusableTargets: ['#name', '#contact-name', '#contact-id', '#save'],
            fieldParams: { '#name': 'name', '#contact-name': 'contact_name', '#contact-id': 'contact_id' },
            onBeforeCommit: (card) => {
                seenCards.push(card)
                return false
            },
        }),
    )
    const run = await compiler.run(app.driver(), {
        name: 'Rowan Patel',
        contact_name: 'Rowan Patel',
        contact_id: 'C-1042',
    })
    assert.equal(run.outcome, 'STOPPED')
    assert.equal(seenCards.length, 1)
    const prepared = zeroPhiPrepareCard(seenCards[0] as StagedCard, 'card-ident')
    const values = Object.values(prepared.staged_bindings)
    assert.ok(!values.includes('(not sent)'), JSON.stringify(prepared.staged_bindings))
    assert.equal(new Set(values).size, 3, JSON.stringify(prepared.staged_bindings))
    assert.equal(prepared.unresolved_slots.length, 0)
})

test('sixth review #5: cloudPrepareGate refuses an approval that overrides staged bindings, supplies extra parameter values, or changes the card', async (t) => {
    type Mode =
        | 'ok'
        | 'override-binding'
        | 'extra-params'
        | 'missing-card'
        | 'changed-labels'
        | 'changed-origin'
        | 'added-portal-name'
        | 'missing-commit-mode'
        | 'missing-nested-resolution'
        | 'missing-operator-id'
        | 'missing-resolved-at'
        | 'wrong-action'
        | 'wrong-res-card-id'
        | 'non-string-binding'
    let mode: Mode = 'ok'
    let enqueued: Record<string, unknown> = {}
    const srv = createServer((req, res) => {
        const u = new URL(req.url ?? '/', 'http://127.0.0.1')
        if (req.method === 'POST' && u.pathname === '/api/prepare') {
            let raw = ''
            req.on('data', (c) => (raw += c))
            req.on('end', () => {
                const body = JSON.parse(raw)
                enqueued = body.card
                res.writeHead(201, { 'content-type': 'application/json' })
                res.end(JSON.stringify({ accepted: true, card: body.card }))
            })
            return
        }
        if (req.method === 'GET' && u.pathname === '/api/prepare') {
            const cardId = u.searchParams.get('card_id') ?? ''
            const baseCard = structuredClone(enqueued)
            const baseBindings = structuredClone(enqueued.staged_bindings as Record<string, string>)
            const baseResolution: Record<string, unknown> = {
                card_id: cardId,
                portal_origin: enqueued.portal_origin,
                commit_mode: enqueued.commit_mode,
                action: 'approve',
                merged_bindings: baseBindings,
                resolution: {
                    card_id: cardId,
                    operator_id: 'op_reviewer',
                    resolved_at_utc: '2026-12-04T00:00:00Z',
                    slot_bindings: {},
                    approve_all: true,
                },
            }
            let returnedCard: Record<string, unknown> | undefined = baseCard
            if (mode === 'override-binding') {
                baseResolution.merged_bindings = { ...baseBindings, '0': '$param_2' }
            } else if (mode === 'extra-params') {
                ;(baseResolution.resolution as Record<string, unknown>).parameter_values = {
                    field_0: 'override@example.com',
                }
            } else if (mode === 'missing-card') {
                returnedCard = undefined
            } else if (mode === 'changed-labels') {
                baseCard.control_labels = { ...(baseCard.control_labels as Record<string, string>), '0': 'Wire amount' }
            } else if (mode === 'changed-origin') {
                baseCard.portal_origin = 'https://other.example'
            } else if (mode === 'added-portal-name') {
                baseCard.portal_name = 'Wrong Portal'
            } else if (mode === 'missing-commit-mode') {
                delete baseResolution.commit_mode
            } else if (mode === 'missing-nested-resolution') {
                delete baseResolution.resolution
            } else if (mode === 'missing-operator-id') {
                delete (baseResolution.resolution as Record<string, unknown>).operator_id
            } else if (mode === 'missing-resolved-at') {
                delete (baseResolution.resolution as Record<string, unknown>).resolved_at_utc
            } else if (mode === 'wrong-action') {
                baseResolution.action = 'reject'
            } else if (mode === 'wrong-res-card-id') {
                baseResolution.card_id = 'ac_other'
            } else if (mode === 'non-string-binding') {
                // Same underlying string value wrapped in an array, so String() coercion would pass.
                baseResolution.merged_bindings = { ...baseBindings, '0': [baseBindings['0']] }
            }
            const payload: Record<string, unknown> = { card_id: cardId, status: 'approved', resolution: baseResolution }
            if (returnedCard !== undefined) payload.card = returnedCard
            res.writeHead(200, { 'content-type': 'application/json' })
            res.end(JSON.stringify(payload))
            return
        }
        res.writeHead(404).end()
    })
    const url = await listen(srv)
    t.after(() => close(srv))
    const gate = cloudPrepareGate(url, { apiKey: 'test-key', pollMs: 10, timeoutMs: 2000 })
    const card: StagedCard = {
        app: 'crm',
        workflowId: 'new-contact',
        itemKey: 'c-1001',
        commitTarget: '#save',
        fields: { '#name': 'Rowan', '#email': 'rowan@example.com', '#contact-id': 'C-1001' },
        bindings: { '#name': 'name', '#email': 'email', '#contact-id': 'contact_id' },
        params: { name: 'Rowan', email: 'rowan@example.com', contact_id: 'C-1001' },
        steps: [],
    }
    mode = 'ok'
    assert.equal(await gate(card), true, 'exact unchanged approval must succeed')
    for (const bad of [
        'override-binding',
        'extra-params',
        'missing-card',
        'changed-labels',
        'changed-origin',
        'added-portal-name',
        'missing-commit-mode',
        'missing-nested-resolution',
        'missing-operator-id',
        'missing-resolved-at',
        'wrong-action',
        'wrong-res-card-id',
        'non-string-binding',
    ] as const) {
        mode = bad
        assert.equal(await gate(card), false, `${bad} must be rejected`)
    }
})

test('seventh review #1: requireReopen false disables drift repair even when cache has check_reopened true and driver can reopen', async (t) => {
    const dir = tempDir(t)
    const app = new FakeFormApp()
    app.reopenKeys = 'params'
    const first = await autoCompile(
        formAgent(),
        options(dir, { reusableTargets: [...FORM_TARGETS, '#email-moved'] }),
    ).run(app.driver(), ROWAN)
    assert.equal(first.outcome, 'VERIFIED', first.reason)
    assert.equal(first.compiled, true, first.reason)

    app.selectors.email = '#email-moved'
    let hookCalls = 0
    const replay = await autoCompile(
        formAgent(),
        options(dir, {
            requireReopen: false,
            reusableTargets: [...FORM_TARGETS, '#email-moved'],
            onDriftRepair: () => {
                hookCalls += 1
                return '#email-moved'
            },
        }),
    ).run(app.driver(), SASHA)
    assert.equal(replay.outcome, 'STOPPED', replay.reason)
    assert.equal(replay.reasonCode, 'repair_unverifiable')
    assert.equal(replay.submits, 0)
    assert.equal(hookCalls, 0)
})

test('seventh review #3: selector context is not dropped across containers of the same tag', () => {
    const html =
        '<div class="toolbar"><button class="outpatient">Filter</button></div>' +
        '<div class="patient-row"><button class="outpatient">Row</button></div>' +
        '<button id="toolbar-btn" class="outpatient">Top</button>' +
        '<button id="row-2" class="outpatient">Other</button>'
    const maskedA = maskHtmlForRepair(html, [], {
        staticSelectors: ['.toolbar button.outpatient'],
    })
    assert.ok(!maskedA.html.includes('outpatient'), `combinator selector must not unmask class on any button: ${maskedA.html}`)

    const maskedB = maskHtmlForRepair(html, [], {
        staticSelectors: ['button#toolbar-btn.outpatient'],
    })
    assert.match(maskedB.html, /<button id="toolbar-btn" class="outpatient">/)
    assert.doesNotMatch(maskedB.html, /<button id="SYM_[0-9A-F]{8}" class="outpatient">/)

    // Exact [class="compact"] matches only exact class attribute equality, not extra classes.
    const exactHtml =
        '<button class="compact">One</button>' +
        '<button class="compact outpatient">Two</button>' +
        '<button class="outpatient compact">Three</button>'
    const maskedExact = maskHtmlForRepair(exactHtml, [], {
        staticSelectors: ['button[class="compact"]'],
    })
    assert.match(maskedExact.html, /<button class="compact">/)
    assert.equal((maskedExact.html.match(/compact/g) ?? []).length, 1, maskedExact.html)
    assert.ok(!maskedExact.html.includes('outpatient'), maskedExact.html)

    // Multi-word [class~="compact outpatient"] matches nothing in CSS and must unmask nothing.
    const maskedMulti = maskHtmlForRepair(exactHtml, [], {
        staticSelectors: ['button[class~="compact outpatient"]'],
    })
    assert.ok(!maskedMulti.html.includes('compact') && !maskedMulti.html.includes('outpatient'), maskedMulti.html)
})

test('seventh review #6: canonicalItemKey rejects numeric IDs, non-ASCII sequences, and pipe-containing multi-part keys while keeping single-part JSON:42 valid', async (t) => {
    assert.throws(() => canonicalItemKey(42 as unknown as string), TypeError)
    assert.throws(() => canonicalItemKey(0.000001 as unknown as string), TypeError)
    assert.throws(() => canonicalItemKey('ID-\u1c89'), TypeError)
    assert.throws(() => canonicalItemKey('ID-\u{105d2}\u0307'), TypeError)
    assert.throws(() => canonicalItemKey('NORTH|WEST', 'REF-9'), TypeError)
    assert.throws(() => canonicalItemKey('NORTH', 'WEST|REF-9'), TypeError)
    assert.throws(() => canonicalItemKey('', 'NORTH|WEST'), TypeError)
    assert.throws(() => canonicalItemKey('   ', 'NORTH|WEST'), TypeError)
    assert.throws(() => canonicalItemKey('JSON:ZONE', 'REF-9'), TypeError)

    // Single-part IDs starting with "JSON:" stay valid and save cleanly.
    const appJsonId = new FakeFormApp()
    const okJsonId = await autoCompile(formAgent(), {
        ...options(tempDir(t), { key: ['contact_id'] }),
    }).run(appJsonId.driver(), { name: 'Rowan', email: 'r@example.com', contact_id: 'JSON:42' })
    assert.equal(okJsonId.outcome, 'VERIFIED', okJsonId.reason)
    assert.equal(okJsonId.itemKey, 'json:42')
    assert.equal(okJsonId.submits, 1)

    // Multi-part keys containing "|" stop before Save with bad_key so no format migration split is possible.
    const appPipe = new FakeFormApp()
    const pipeRes = await autoCompile(formAgent(), {
        ...options(tempDir(t), { key: ['name', 'contact_id'] }),
    }).run(appPipe.driver(), { name: 'NORTH|WEST', email: 'r@example.com', contact_id: 'REF-9' })
    assert.equal(pipeRes.outcome, 'STOPPED', pipeRes.reason)
    assert.equal(pipeRes.reasonCode, 'bad_key')
    assert.equal(pipeRes.submits, 0)
    assert.equal(appPipe.saveAttempts, 0)

    const app = new FakeFormApp()
    const res = await autoCompile(formAgent(), {
        workflowId: 'num-key',
        cacheDir: tempDir(t),
        settle: FAST,
        key: ['contact_id'],
    }).run(app.driver(), { name: 'Rowan', email: 'rowan@example.com', contact_id: 42 as unknown as string })
    assert.equal(res.outcome, 'STOPPED')
    assert.match(res.reason, /requires string parts/)
    assert.equal(res.submits, 0)
    assert.equal(app.saveAttempts, 0)

    // RemoteWorkLease.status must reject missing `record`, mismatched `app`/`item_key` on `record: null`,
    // and non-string identity fields inside a populated record.
    let statusBody: unknown = { ok: true }
    const badSrv = createServer((_req, res) => {
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end(JSON.stringify(statusBody))
    })
    const badUrl = await listen(badSrv)
    t.after(() => close(badSrv))
    const remote = new RemoteWorkLease(badUrl, { hmacKey: '0123456789abcdef0123456789abcdef' })
    statusBody = { ok: true }
    await assert.rejects(() => remote.status('crm', 'c-1001'), LeaseUnavailable)
    statusBody = { app: 'other', item_key: '0'.repeat(64), record: null }
    await assert.rejects(() => remote.status('crm', 'c-1001'), LeaseUnavailable)
    const expectedKey = leaseItemDigest('0123456789abcdef0123456789abcdef', 'c-1001')
    statusBody = {
        app: 'crm',
        item_key: expectedKey,
        record: {
            app: ['crm'],
            item_key: [expectedKey],
            holder: 'w',
            fence: 1,
            state: 'COMMITTED',
            uncertain: false,
            claimed_at: '2026-12-04T00:00:00Z',
            expires_at: '2026-12-04T00:01:00Z',
            committed_at: '2026-12-04T00:00:05Z',
            note: '',
        },
    }
    await assert.rejects(() => remote.status('crm', 'c-1001'), LeaseUnavailable)
})

// -- receipts and keys across languages ---------------------------------------

test('canonical JSON sorts keys by code point, as Python does', { skip: pythonSkip }, () => {
    const value = { '': 1, '\u{10000}': 2, a: { 'é': 1, z: 2 } }
    const py = runPython('import json, sys; v = json.load(sys.stdin); print(json.dumps(json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=True)))', value)
    assert.equal(canonicalJson(value), py)
})

test('canonicalItemKey matches Python canonical_item_key across ASCII IDs and stringified numbers', { skip: pythonSkip }, () => {
    const rawJson = JSON.stringify([
        ['  C-1001 ', 'ROWAN  Vale'],
        ['42', '42.0', '0.000001'],
        ['  abc\t\ndef  ', 'X-Y_Z'],
    ])
    const parts = JSON.parse(rawJson) as string[][]
    const py = runPython(
        'import json, sys\nfrom openadapt.transducer_concurrency import canonical_item_key\nprint(json.dumps([canonical_item_key(*p) for p in json.load(sys.stdin)]))',
        parts,
    ) as string[]
    assert.deepEqual(
        parts.map((p) => canonicalItemKey(...p)),
        py,
    )
})
