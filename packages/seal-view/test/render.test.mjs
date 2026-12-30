// What the components render before any effect runs (react-dom/server): the
// hooks a host's tests and an accessibility check rely on.
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createElement as h } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { InspectorSealCard } from '../src/components/InspectorSeal.jsx'
import SealArt, { MiniIris } from '../src/components/SealArt.jsx'
import { ReceiptJob } from '../src/components/SealPageParts.jsx'
import { programFromContext } from '../src/components/SealMap.jsx'
import SealPage from '../src/components/SealPage.jsx'
import { verifyReceipt } from '../src/lib/receiptRecord.mjs'
import { sealPageProps } from '../src/lib/sealProps.mjs'
import { verifiedJobSummary } from '../src/lib/sealSummary.mjs'

const here = path.dirname(fileURLToPath(import.meta.url))
const fixtures = path.join(here, '..', '..', '..', 'tests', 'fixtures', 'seal_view')
const read = (...p) => fs.readFileSync(path.join(fixtures, ...p))
const keys = JSON.parse(read('keys.json'))
const spec = JSON.parse(read('program.json'))
const files = { report: new Uint8Array(read('run-1', 'report.json')), sealText: read('run-1', 'seal.json').toString('utf8') }
const props = () => sealPageProps({ files, keys, program: { spec }, about: { app: 'MockMed', job: 'Add a triage note' } })
const svgOf = (html) => /<svg class="[^"]*"[^>]*viewBox="0 0 600 600"[^>]*>/.exec(html)[0]

describe('SealArt', () => {
    it('is marked, and named when it has a label', async () => {
        const { page } = await props()
        const html = renderToStaticMarkup(h(SealArt, { rings: page.rings, tone: page.tone, digest: page.irisSeed, label: 'The receipt' }))
        expect(html).toMatch(/^<div class="[^"]*" data-seal-art=""/)
        expect(svgOf(html)).toContain('role="group"')
        expect(svgOf(html)).toContain('aria-label="The receipt"')
        expect(svgOf(html)).not.toContain('aria-hidden')
    })
    it('is hidden from assistive tech when its label is empty', async () => {
        const { page } = await props()
        const html = renderToStaticMarkup(
            h(SealArt, { rings: page.rings, tone: page.tone, digest: page.irisSeed, variant: 'emblem', still: true, label: '', theme: 'light' })
        )
        expect(svgOf(html)).toContain('aria-hidden="true"')
        expect(svgOf(html)).not.toContain('role=')
        expect(svgOf(html)).not.toContain('aria-label')
    })
    it("marks the small iris, and names the receipt's step", async () => {
        expect(renderToStaticMarkup(h(MiniIris, { seed: 'a'.repeat(64), tone: 'ok' }))).toContain('data-seal-art=""')
        const { page } = await props()
        const html = renderToStaticMarkup(h(SealArt, { rings: page.rings, tone: page.tone, digest: page.irisSeed, label: 'x' }))
        expect(html).toContain("The receipt&#x27;s step: the save OpenAdapt confirmed by reading the record back")
    })
})

describe('InspectorSealCard', () => {
    const seal = { n: 3, href: '/r/abc', irisSeed: 'a'.repeat(64), tone: 'ok', line: 'Saved · 2 of 2 record checks confirmed', anchor: { kind: 'save', step: 4 } }
    it('on a landing map: the receipt step, its link and the others on it', () => {
        const html = renderToStaticMarkup(h(InspectorSealCard, { seals: [seal, { ...seal, n: 4, href: '/r/def' }] }))
        expect(html).toContain('data-seal-card="open"')
        expect(html).toContain('Receipt step · referral 3')
        expect(html).toContain('OpenAdapt confirmed this save by reading the record back, and the machine that ran it signed the receipt.')
        expect(html).toContain('Open the receipt →')
        expect(html).toContain('Also on this step:')
    })
    it('on the receipt page: no button back', () => {
        const html = renderToStaticMarkup(h(InspectorSealCard, { seals: [seal], here: true }))
        expect(html).toContain('data-seal-card="here"')
        expect(html).toContain('This is the step the receipt certifies')
        expect(html).not.toContain('Open the receipt')
    })
})

describe('SealPage', () => {
    it("keeps its test hooks beside the state attributes, and calls nothing while it renders", async () => {
        const { page } = await props()
        const events = []
        const html = renderToStaticMarkup(
            h(SealPage, {
                seal: page,
                host: { live: false, signer: 'this_computer', signerLabel: 'Signed by the computer that ran it · key 1a2b3c4d', onEvent: (...e) => events.push(e) },
            })
        )
        expect(html).toMatch(/<p class="[^"]*" data-signer="pending" data-testid="receipt-signer"><span>Checking who signed it<\/span><\/p>/)
        expect(events).toEqual([])
    })
    it('renders with an old host, with no new options', async () => {
        const { page } = await props()
        expect(renderToStaticMarkup(h(SealPage, { seal: page, host: { live: false } }))).toContain('data-testid="receipt-signer"')
        expect(renderToStaticMarkup(h(SealPage, { seal: page }))).toContain('data-signer="pending"')
    })
})

describe('the job and worker, by the state of the check', () => {
    const vectors = path.join(here, '..', '..', 'types', 'tests', 'vectors', 'record-run-v1')
    const vector = (name) => JSON.parse(fs.readFileSync(path.join(vectors, name), 'utf8')).document
    const registry = JSON.parse(fs.readFileSync(path.join(vectors, 'registry.json'), 'utf8'))
    // The page's result for a receipt, as SealPage's withRecord returns it.
    const resultFor = async (name) => {
        const record = await verifyReceipt(vector(name), registry)
        return { ok: record.ok, reason: record.reason, record }
    }
    const draw = (result) => renderToStaticMarkup(h(ReceiptJob, { result }))
    const hidden = (result) => {
        expect(verifiedJobSummary(result)).toBeNull()
        expect(draw(result)).toBe('')
    }
    afterEach(() => vi.unstubAllGlobals())

    it('verified: shown, in plain words, from the verified statement', async () => {
        const html = draw(await resultFor('valid-job-binding.json'))
        expect(html).toContain('data-testid="receipt-job"')
        expect(html).toContain('A compiled program')
        expect(html).toContain('intake-item-0001')
        expect(html).not.toMatch(/job_binding|obligation_id|worker_kind|compiled_replay/)
    })
    it('verified, naming no job: nothing', async () => {
        hidden(await resultFor('valid.json'))
    })
    it('pending: neither the page nor its props hold the claim', async () => {
        hidden(null)
        const receiptText = JSON.stringify(vector('valid-job-binding.json'))
        const { page } = await sealPageProps({ files: { report: files.report, receiptText }, keys, program: { spec } })
        expect(JSON.stringify(page)).not.toContain('intake-item-0001')
        const html = renderToStaticMarkup(h(SealPage, { seal: page, host: { live: false } }))
        expect(html).toContain('data-verdict="pending"')
        expect(html).not.toMatch(/receipt-job|Job and worker|intake-item-0001/)
    })
    it('unavailable: files not loaded, or a browser with no Ed25519', async () => {
        hidden({ ok: false, reason: 'not_loaded', steps: [] })
        hidden({ ok: false, reason: 'unsupported', steps: [] })
        const { subtle } = globalThis.crypto
        vi.stubGlobal('crypto', {
            subtle: {
                digest: (...a) => subtle.digest(...a),
                importKey: async () => {
                    throw new Error('Unrecognized name.')
                },
            },
        })
        const result = await resultFor('valid-job-binding.json')
        expect(result.reason).toBe('verifier_unavailable')
        hidden(result)
    })
    it('failed: an edited or malformed receipt', async () => {
        const edited = await resultFor('tampered-job-binding.json')
        expect(edited.reason).toBe('bad_signature')
        hidden(edited)
        const malformed = await resultFor('invalid-job-binding.json')
        expect(malformed.reason).toBe('malformed')
        hidden(malformed)
    })
    it('failed: the receipt verifies, but the report or the log entry does not', async () => {
        const { record } = await resultFor('valid-job-binding.json')
        expect(record.ok).toBe(true)
        hidden({ ok: false, reason: 'subject_mismatch', record })
        hidden({ ok: false, reason: 'inconsistent', record: { ...record, ok: false, reason: 'inconsistent' } })
        hidden({ ok: true, reason: null, record: { ...record, ok: false } })
    })
    it('verified by the older seal alone: no receipt, so no job', () => {
        hidden({ ok: true, sealOk: true, reason: null, steps: [] })
    })
})

describe("SealMap's archived program context", () => {
    const digest = 'd'.repeat(64)
    const folds = { groups: [], source: { body_content_digest: digest } }
    it("is used only when its folds name the receipt's program", () => {
        expect(programFromContext({ spec, folds, titles: { a: 'A' } }, digest)).toEqual({ spec, folds, titles: { a: 'A' }, digest })
        expect(programFromContext({ spec, folds }, 'e'.repeat(64))).toBeNull()
        expect(programFromContext({ spec, folds: { groups: [] } }, digest)).toBeNull()
        expect(programFromContext({ spec, folds }, null)).toBeNull()
        expect(programFromContext({ spec, folds: { groups: [] } }, undefined)).toBeNull()
        expect(programFromContext(null, digest)).toBeNull()
        expect(programFromContext({ folds }, digest)).toBeNull()
    })
    it("takes its titles from the run's steps, and refuses a run of another program", () => {
        const run = { steps: [{ intent: 'not an intent of this program' }] }
        expect(programFromContext({ spec, folds, run }, digest)).toBeNull()
        expect(programFromContext({ spec, folds }, digest).titles).toEqual({})
    })
})
