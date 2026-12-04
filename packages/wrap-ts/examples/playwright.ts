// Run 1 with an agent, Run 2 with no agent, against a local contact form.
//
//   npm run build:test && node build/examples/playwright.js
//
// The "agent" below is a fixed script so the example runs offline. Put your
// own agent there: a Stagehand or Browser Use loop, or a model call that
// returns actions. It gets the recording driver and calls `submit` for the
// one save. With the `playwright` package installed, import `chromium` from
// 'playwright' instead of 'playwright-core'.
//
// `reopenText` opens the saved contact in a new tab and returns its fields
// keyed by the selectors the agent filled (keying by parameter name works too,
// and survives a repaired selector), so the check compares each stored
// value with what was typed, not only the success page. A driver without it
// stops before typing; pass `requireReopen: false` to check the screen alone
// (the receipt then says `same_screen`). `reusableUrls` names the one page
// every record starts from and `reusableTargets` the controls on it that are
// the same for every record; without both the run is not compiled, and Run 2
// calls the agent again.
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import { chromium } from 'playwright-core'

import { autoCompile, generateSigningKey, verifyReceipt, wrapPlaywrightPage, type FunctionAgent } from '../src/index.js'
import { startDemoApp } from './demoApp.js'

const app = await startDemoApp()
const cacheDir = mkdtempSync(join(tmpdir(), 'openadapt-example-'))
const { privateKeyPem, publicKeyPem } = generateSigningKey()
const browser = await chromium.launch({ headless: true })

const agent: FunctionAgent = async (driver, params) => {
    await driver.goto(`${app.url}/contacts/new`)
    await driver.fill('#name', String(params.name))
    await driver.fill('#email', String(params.email))
    await driver.fill('#contact-id', String(params.contact_id))
    await driver.submit('#save')
}

const reopenText = async (params: Record<string, string | number | boolean>) => {
    const tab = await browser.newPage()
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

const compiler = autoCompile(agent, {
    workflowId: 'new-contact',
    app: 'demo-crm',
    cacheDir,
    signingKey: privateKeyPem,
    reusableUrls: [`${app.url}/contacts/new`],
    reusableTargets: ['#name', '#email', '#contact-id', '#save'],
})

try {
    const people = [
        { name: 'Rowan Vale', email: 'rowan@example.com', contact_id: 'C-1001' },
        { name: 'Sasha Kerr', email: 'sasha@example.com', contact_id: 'C-1002' },
        { name: 'Sasha Kerr', email: 'sasha@example.com', contact_id: 'C-1002' },
    ]
    for (const params of people) {
        const page = await browser.newPage()
        const result = await compiler.run(wrapPlaywrightPage(page, { reopenText }), params)
        await page.close()
        console.log(
            `${params.contact_id}: ${result.outcome} (${result.mode}), agent calls ${result.agentCalls}, ` +
                `saves ${result.submits}, receipt ${result.receipt.outcome} (${result.receipt.checked_how}), ` +
                `signature ${verifyReceipt(result.receipt, publicKeyPem) ? 'verifies' : 'does not verify'}`,
        )
    }
    console.log(`the app saved ${app.saved.length} contacts`)
} finally {
    await browser.close()
    await app.close()
    rmSync(cacheDir, { recursive: true, force: true })
}
