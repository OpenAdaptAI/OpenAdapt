// What the components render before any effect runs (react-dom/server): the
// hooks a host's tests and an accessibility check rely on.
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createElement as h } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { InspectorSealCard } from '../src/components/InspectorSeal.jsx'
import SealArt, { MiniIris } from '../src/components/SealArt.jsx'
import { programFromContext } from '../src/components/SealMap.jsx'
import SealPage from '../src/components/SealPage.jsx'
import { sealPageProps } from '../src/lib/sealProps.mjs'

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
    it('shows the job and worker only when the receipt names them', async () => {
        const vectors = path.join(here, '..', '..', 'types', 'tests', 'vectors', 'record-run-v1')
        const htmlFor = async (name) => {
            const { document } = JSON.parse(fs.readFileSync(path.join(vectors, name), 'utf8'))
            const { page } = await sealPageProps({ files: { report: files.report, receiptText: JSON.stringify(document) }, keys, program: { spec } })
            return renderToStaticMarkup(h(SealPage, { seal: page, host: { live: false } }))
        }
        const bound = await htmlFor('valid-job-binding.json')
        expect(bound).toContain('data-testid="receipt-job"')
        expect(bound).toContain('A compiled program')
        expect(bound).toContain('intake-item-0001')
        expect(bound).not.toMatch(/job_binding|obligation_id|worker_kind|compiled_replay/)
        const plain = await htmlFor('valid.json')
        expect(plain).not.toContain('receipt-job')
        expect(plain).not.toContain('Job and worker')
    })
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
