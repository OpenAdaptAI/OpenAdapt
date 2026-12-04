// Run 1 -> Run 2 in a real headless Chromium against a real HTTP form.
// Skips when no Playwright Chromium is installed (`npx playwright-core install chromium-headless-shell`),
// except under CI, where a missing browser fails the test instead.
import assert from 'node:assert/strict'
import { after, test } from 'node:test'

import { chromium, type Browser } from 'playwright-core'

import { autoCompile, generateSigningKey, verifyReceipt, wrapPlaywrightPage, type FunctionAgent } from '../src/index.js'
import { startDemoApp } from '../examples/demoApp.js'
import { tempDir } from './helpers.js'

let browser: Browser | null = null
let skip: string | false = false
try {
    browser = await chromium.launch({ headless: true })
} catch (err) {
    if (process.env.CI) throw err
    skip = `no Playwright Chromium: ${(err as Error).message.split('\n')[0]}`
}
after(() => browser?.close())

test('headless Chromium: Run 1 compiles, Run 2 replays with 0 agent calls, a moved Save button stops', { skip }, async (t) => {
    const app = await startDemoApp()
    t.after(() => app.close())
    const b = browser as Browser
    const keys = generateSigningKey()
    let calls = 0
    const agent: FunctionAgent = async (d, p) => {
        calls += 1
        await d.goto(`${app.url}/contacts/new`)
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    }
    const compiler = autoCompile(agent, {
        workflowId: 'new-contact',
        app: 'demo-crm',
        cacheDir: tempDir(t),
        signingKey: keys.privateKeyPem,
        settle: { initialDelayMs: 100, maxPolls: 3, budgetMs: 5000 },
        leaseWaitMs: 200,
        reusableUrls: [`${app.url}/contacts/new`],
        reusableTargets: ['#name', '#email', '#contact-id', '#save'],
    })
    // Open the saved contact in a new tab and read its fields, as a person would.
    const reopenText = async (params: Record<string, string | number | boolean>) => {
        const tab = await b.newPage()
        try {
            const resp = await tab.goto(`${app.url}/contacts/${encodeURIComponent(String(params.contact_id))}`)
            if (!resp || resp.status() === 404) return null
            return await tab.$$eval('[data-field]', (els) =>
                Object.fromEntries(els.map((e) => [e.getAttribute('data-field') ?? '', e.textContent ?? ''])),
            )
        } finally {
            await tab.close()
        }
    }
    const runOn = async (params: Record<string, string>, timeoutMs = 5000) => {
        const page = await b.newPage()
        try {
            return await compiler.run(wrapPlaywrightPage(page, { timeoutMs, reopenText }), params)
        } finally {
            await page.close()
        }
    }

    const run1 = await runOn({ name: 'Rowan Vale', email: 'rowan@example.com', contact_id: 'C-1001' })
    assert.equal(run1.outcome, 'VERIFIED', run1.reason)
    assert.equal(run1.compiled, true)
    assert.equal(run1.receipt.checked_how, 'reopened')
    const run2 = await runOn({ name: 'Sasha Kerr', email: 'sasha@example.com', contact_id: 'C-1002' })
    assert.equal(run2.outcome, 'VERIFIED', run2.reason)
    assert.equal(run2.agentCalls, 0)
    assert.equal(calls, 1)
    assert.ok(verifyReceipt(run2.receipt, keys.publicKeyPem))
    const dup = await runOn({ name: 'Sasha Kerr', email: 'sasha@example.com', contact_id: 'C-1002' })
    assert.equal(dup.outcome, 'DUPLICATE_SKIPPED')
    assert.deepEqual(
        app.saved.map((r) => r.contact_id),
        ['C-1001', 'C-1002'],
    )

    app.options.saveButtonId = 'save-contact'
    const drift = await runOn({ name: 'Jordan Pike', email: 'jordan@example.com', contact_id: 'C-1003' }, 1000)
    assert.equal(drift.outcome, 'STOPPED')
    assert.equal(drift.receipt.outcome, 'uncertain')
    assert.match(drift.reason, /UNKNOWN \(TimeoutError/)
    assert.equal(app.saved.length, 2)
})
