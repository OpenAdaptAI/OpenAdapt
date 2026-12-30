// @vitest-environment jsdom
// A mounted SealPage given another receipt, without the host remounting it:
// nothing loaded or checked for the first run may show on the second.
import fs from 'node:fs'
import path from 'node:path'
import { createHash, generateKeyPairSync, sign, webcrypto } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { act, createElement as h } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import SealPage from '../src/components/SealPage.jsx'
import { canonicalJson } from '../src/lib/localSeal.mjs'
import { PAYLOAD_TYPE, pae } from '../src/lib/receiptRecord.mjs'
import { sealPageProps } from '../src/lib/sealProps.mjs'

const here = path.dirname(fileURLToPath(import.meta.url))
const repo = path.join(here, '..', '..', '..')
const readJson = (...p) => JSON.parse(fs.readFileSync(path.join(repo, ...p), 'utf8'))
const keys = readJson('tests', 'fixtures', 'seal_view', 'keys.json')
const spec = readJson('tests', 'fixtures', 'seal_view', 'program.json')
const report = readJson('tests', 'fixtures', 'seal_view', 'run-1', 'report.json')
const vector = readJson('packages', 'types', 'tests', 'vectors', 'record-run-v1', 'valid-job-binding.json').document
const statement = JSON.parse(Buffer.from(vector.payload, 'base64').toString('utf8'))

const { publicKey, privateKey } = generateKeyPairSync('ed25519')
const rawKey = publicKey.export({ format: 'der', type: 'spki' }).subarray(-32)
const keyId = `seal-ed25519-${createHash('sha256').update(rawKey).digest('hex').slice(0, 16)}`
const receiptKeys = {
    schema: 'openadapt.receipt-keys/v1',
    keys: [{ key_id: keyId, public_key: rawKey.toString('base64'), role: 'this_computer', status: 'active' }],
}

// A run with its own report and a receipt that verifies; `item` names its job, or null.
async function run(id, item) {
    const bytes = new Uint8Array(Buffer.from(JSON.stringify({ ...report, run_id: id })))
    const st = structuredClone(statement)
    st.subject.find((x) => x.name === 'report.json').digest.sha256 = createHash('sha256').update(bytes).digest('hex')
    if (item) st.predicate.job_binding = { ...st.predicate.job_binding, obligation_id: item, attempt_id: `${item}-attempt-1` }
    else delete st.predicate.job_binding
    const payload = new Uint8Array(Buffer.from(canonicalJson(st)))
    const receiptText = JSON.stringify({
        payloadType: PAYLOAD_TYPE,
        payload: Buffer.from(payload).toString('base64'),
        signatures: [{ keyid: keyId, sig: sign(null, pae(PAYLOAD_TYPE, payload), privateKey).toString('base64') }],
    })
    const files = { report: bytes, sealText: null, receiptText, receiptAnchorText: null, receiptKeys }
    const { page } = await sealPageProps({ files, keys, program: { spec }, about: { id, app: 'MockMed', job: 'Add a triage note' } })
    return { page, files, loadFiles: vi.fn(async () => ({ ...files, report: bytes.slice() })) }
}

let root
let box
const show = ({ page, loadFiles }) =>
    // A fresh host and a fresh copy of the props each time, as a host's render makes them.
    act(async () => root.render(h(SealPage, { seal: structuredClone(page), host: { live: false, loadFiles: () => loadFiles() } })))
const job = () => box.querySelector('[data-testid="receipt-job"]')
const valid = () => box.querySelector('[data-verdict]').getAttribute('data-verdict') === 'valid'
const settle = () => act(async () => new Promise((r) => setTimeout(r, 60)))
const untilValid = async () => {
    for (let i = 0; i < 50 && !valid(); i++) await settle()
    expect(valid()).toBe(true)
}
const clickVerify = () =>
    act(async () => {
        const button = [...box.querySelectorAll('button')].find((b) => /^(Verify|Check)/.test(b.textContent.trim()))
        expect(button.disabled).toBe(false)
        button.click()
    })

beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
    vi.stubGlobal('crypto', webcrypto)
    // Reduced motion: the page checks at once, with no assembly or sweep.
    vi.stubGlobal('matchMedia', (query) => ({
        matches: query.includes('reduced-motion'),
        addEventListener() {},
        removeEventListener() {},
    }))
    // jsdom draws nothing: the iris gets a canvas that accepts every call.
    vi.stubGlobal('Path2D', class {})
    const context = new Proxy({}, { get: (t, k) => t[k] ?? (() => ({ addColorStop() {} })), set: (t, k, v) => ((t[k] = v), true) })
    vi.spyOn(window.HTMLCanvasElement.prototype, 'getContext').mockReturnValue(context)
    window.history.replaceState(null, '', '/')
    box = document.body.appendChild(document.createElement('div'))
    root = createRoot(box)
})
afterEach(async () => {
    await act(async () => root.unmount())
    box.remove()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

// Whole-page renders are slow on a loaded machine; a timed-out act() breaks the tests after it.
describe('SealPage given another receipt while mounted', { timeout: 60_000 }, () => {
    const showVerifiedA = async () => {
        const a = await run('run-a', 'item-a')
        await show(a)
        await untilValid()
        expect(job().textContent).toContain('item-a')
        return a
    }

    it('bound to unbound: no job at once, nor after its own check', async () => {
        await showVerifiedA()
        const b = await run('run-b', null)
        await show(b)
        expect(job()).toBeNull()
        await untilValid()
        expect(b.loadFiles).toHaveBeenCalledTimes(1)
        expect(job()).toBeNull()
        expect(box.textContent).not.toContain('item-a')
    })

    it('bound to unbound, then Verify clicked: still no job', async () => {
        await showVerifiedA()
        await show(await run('run-b', null))
        await untilValid()
        await clickVerify()
        await settle()
        await untilValid()
        expect(job()).toBeNull()
        expect(box.textContent).not.toContain('item-a')
    })

    it("bound to another job: only the second run's job, once it is checked", async () => {
        await showVerifiedA()
        const c = await run('run-c', 'item-c')
        await show(c)
        expect(job()).toBeNull()
        await untilValid()
        expect(c.loadFiles).toHaveBeenCalledTimes(1)
        expect(job().textContent).toContain('item-c')
        expect(box.textContent).not.toContain('item-a')
    })

    it("the first run's files arriving after the switch change nothing", async () => {
        const a = await run('run-a', 'item-a')
        let arrive
        a.loadFiles = vi.fn(() => new Promise((r) => (arrive = () => r(a.files))))
        await show(a)
        await settle()
        expect(a.loadFiles).toHaveBeenCalledTimes(1)
        await show(await run('run-b', null))
        await untilValid()
        await act(async () => arrive())
        await settle()
        expect(job()).toBeNull()
        await clickVerify()
        await settle()
        await untilValid()
        expect(job()).toBeNull()
    })

    it('the same receipt in fresh props keeps its verdict and is not loaded again', async () => {
        const a = await showVerifiedA()
        await show(a)
        await settle()
        expect(valid()).toBe(true)
        expect(job().textContent).toContain('item-a')
        expect(a.loadFiles).toHaveBeenCalledTimes(1)
    })
})
