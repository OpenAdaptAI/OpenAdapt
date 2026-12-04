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
// `reopenText` opens the saved contact in a new tab, so the check reads the
// stored record and not only the success page. A driver without it stops
// before typing; pass `requireReopen: false` to check the screen alone (the
// receipt then says `same_screen`).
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
        await tab.goto(`${app.url}/contacts/${encodeURIComponent(String(params.contact_id))}`)
        return await tab.innerText('body')
    } finally {
        await tab.close()
    }
}

const compiler = autoCompile(agent, { workflowId: 'new-contact', app: 'demo-crm', cacheDir, signingKey: privateKeyPem })

try {
    const people = [
        { name: 'Ada Lovelace', email: 'ada@example.com', contact_id: 'C-1001' },
        { name: 'Grace Hopper', email: 'grace@example.com', contact_id: 'C-1002' },
        { name: 'Grace Hopper', email: 'grace@example.com', contact_id: 'C-1002' },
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
