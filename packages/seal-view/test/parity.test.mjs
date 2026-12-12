// The pieces openadapt.ai's receipt page needs from the package: the signer
// line, the host's telemetry, the record-checks wording, the evidence-scope
// words (the same table as packages/types check_level.py) and the receipt path
// in checkReceipt, and the emblem's light theme in styles.css.
import { createHash, generateKeyPairSync, sign } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import * as esbuild from 'esbuild'
import { describe, expect, it } from 'vitest'
import { hostEmitter, verifyClickProps } from '../src/lib/hostEvents.mjs'
import { canonicalJson } from '../src/lib/localSeal.mjs'
import { checkReceipt } from '../src/lib/receiptCheck.mjs'
import {
    CHECK_LEVELS,
    PAYLOAD_TYPE,
    REGISTRY_SCHEMA,
    EVIDENCE_SCOPE_BASES,
    OUTCOME_WORDS,
    SCREEN_BASES,
    evidenceScopeOutcomeWord,
    levelForBasis,
    pae,
} from '../src/lib/receiptRecord.mjs'
import { recordChecksLine } from '../src/lib/recordChecks.mjs'
import { sealOutcomeLine } from '../src/lib/sealOutcome.mjs'
import { signerLine } from '../src/lib/signerLine.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const vectors = join(here, '..', '..', 'types', 'tests', 'vectors', 'record-run-v1')
const vector = (name) => JSON.parse(readFileSync(join(vectors, name), 'utf8'))
const registry = vector('registry.json')
const SITE = 'Signed by the computer that ran it · key 1a2b3c4d'

describe('signerLine', () => {
    it('says nothing about the signer until the check ends', () => {
        expect(signerLine({ verdict: null, label: SITE })).toEqual({ state: 'pending', text: 'Checking who signed it' })
    })
    it("uses the host's exact words for a verified older seal", () => {
        expect(signerLine({ verdict: 'valid', result: { ok: true }, label: SITE })).toEqual({ state: 'signed', text: SITE })
    })
    it('keeps the defaults when the host gives no words', () => {
        expect(signerLine({ verdict: 'valid', result: { ok: true } }).text).toBe('Signed by a pinned key')
        expect(signerLine({ verdict: 'valid', result: { ok: true }, role: 'this_computer' }).text).toBe('Signed by this computer')
        expect(signerLine({ verdict: 'valid', result: { ok: true }, role: 'demo', label: SITE })).toEqual({
            state: 'demo',
            text: 'Demo key: checks only in this demo',
        })
        expect(signerLine({ verdict: 'valid', result: { ok: true }, demo: true }).state).toBe('demo')
    })
    it('never names a signer for a failed check, whatever the host says', () => {
        const fails = (reason) => signerLine({ verdict: 'fails', result: { ok: false, reason }, label: SITE })
        expect(fails('bad_signature')).toEqual({ state: 'fails', text: 'Not verified: the receipt was changed after it was signed' })
        expect(fails('revoked_key').text).toBe('Not verified: the signing key was revoked')
        expect(fails('malformed').text).toBe('Not verified: malformed receipt')
        // The older seal's check stops at the report's digest, before the key.
        expect(fails('subject_mismatch').text).toBe("Not verified: the report doesn't match the receipt")
        expect(fails('anchor_missing').text).toBe('Not verified')
        for (const reason of ['unknown_key', 'key_mismatch', 'ambiguous_key'])
            expect(fails(reason)).toEqual({ state: 'unknown', text: 'Not verified: unknown signer' })
        expect(signerLine({ verdict: 'unsupported', result: { ok: false, reason: 'unsupported' }, label: SITE })).toEqual({
            state: 'unchecked',
            text: 'Not verified here',
        })
    })
    it("names a receipt's own signer, with the host's words for this computer", () => {
        const record = { ok: true, demo: false, signerLines: ['Signed by this computer', 'Countersigned by OpenAdapt Cloud'] }
        expect(signerLine({ verdict: 'valid', result: { record } })).toEqual({
            state: 'signed',
            text: 'Signed by this computer · Countersigned by OpenAdapt Cloud',
        })
        expect(signerLine({ verdict: 'valid', result: { record }, label: SITE }).text).toBe(`${SITE} · Countersigned by OpenAdapt Cloud`)
        expect(signerLine({ verdict: 'fails', result: { record: { ok: false, reason: 'unknown_signer', signerLines: ['x'] } } })).toEqual({
            state: 'unknown',
            text: 'Not verified: unknown signer',
        })
        const changed = { ok: false, reason: 'bad_signature', signerLines: ['Not verified: the receipt was changed after it was signed'] }
        expect(signerLine({ verdict: 'fails', result: { record: changed }, label: SITE }).text).toBe(changed.signerLines[0])
    })
    it('never says "Signed by" when the receipt checks but the report does not', () => {
        const record = { ok: true, demo: false, signerLines: ['Signed by this computer'] }
        expect(signerLine({ verdict: 'fails', result: { ok: false, reason: 'subject_mismatch', record }, label: SITE })).toEqual({
            state: 'fails',
            text: "Not verified: the report doesn't match the receipt",
        })
        expect(signerLine({ verdict: 'fails', result: { ok: false, reason: 'something_new', record }, label: SITE })).toEqual({
            state: 'fails',
            text: 'Not verified',
        })
        expect(signerLine({ verdict: 'unsupported', result: { ok: false, reason: 'unsupported', record }, label: SITE })).toEqual({
            state: 'unchecked',
            text: 'Not verified here',
        })
    })
})

describe('host telemetry', () => {
    it('reports general event names and payloads', () => {
        const seen = []
        const emit = hostEmitter((name, props) => seen.push([name, props]))
        emit('verify_click', verifyClickProps(null))
        emit('verify_click', verifyClickProps(null, 'restore'))
        emit('verify_click', verifyClickProps({ id: 'report-outcome', label: 'x' }))
        emit('share_copied', { kind: 'link' })
        expect(seen).toEqual([
            ['verify_click', { mode: 'verify' }],
            ['verify_click', { mode: 'restore' }],
            ['verify_click', { mode: 'tamper', tamper_id: 'report-outcome' }],
            ['share_copied', { kind: 'link' }],
        ])
    })
    it('does nothing without a callback, and survives one that throws', () => {
        expect(() => hostEmitter(null)('verify_click', {})).not.toThrow()
        expect(() => hostEmitter('not a function')('verify_click', {})).not.toThrow()
        expect(() =>
            hostEmitter(() => {
                throw new Error('analytics down')
            })('verify_click', {})
        ).not.toThrow()
    })
})

describe('record checks wording', () => {
    it('counts checks, not fields or reads', () => {
        expect(recordChecksLine(2, 3)).toBe('2 of 3 record checks confirmed')
        const rings = { counts: { readbacksPassed: 2, readbacks: 2 }, anchor: { kind: 'save', step: 4 } }
        expect(sealOutcomeLine({ rings, label: 'Saved and checked' }, true)).toBe('Saved and checked · 2 of 2 record checks confirmed · signature valid')
        expect(sealOutcomeLine({ rings: { ...rings, anchor: { kind: 'stop', step: 1 } }, stopReason: 'possible duplicate' }, false)).toBe(
            'Stopped: possible duplicate'
        )
    })
})

// The Python table (packages/types/openadapt_types/check_level.py), read from
// its source so the two can't drift apart.
const python = readFileSync(join(here, '..', '..', 'types', 'openadapt_types', 'check_level.py'), 'utf8')
const tuple = (name) => {
    const m = new RegExp(`^${name}: tuple\\[[^\\]]+\\] = \\(([^)]*)\\)`, 'm').exec(python)
    if (!m) throw new Error(`${name} not found in check_level.py`)
    return [...m[1].matchAll(/"([a-z_A-Z]+)"/g)].map((x) => x[1])
}

describe('evidence scope', () => {
    it('has the same bases, screen bases and words as packages/types', () => {
        expect(EVIDENCE_SCOPE_BASES).toEqual(tuple('BASES'))
        expect(SCREEN_BASES).toEqual(tuple('SCREEN_BASES'))
        expect(OUTCOME_WORDS).toEqual(tuple('OUTCOME_WORDS'))
        const block = /^_BASIS_LEVEL: dict\[str, CheckLevel\] = \{([^}]*)\}/m.exec(python)[1]
        const pairs = [...block.matchAll(/"([a-z_]+)": CheckLevel\.([A-Z_]+)/g)]
        expect(pairs.map((m) => m[1])).toEqual(EVIDENCE_SCOPE_BASES)
        for (const m of pairs) expect(levelForBasis(m[1])).toBe(m[2].toLowerCase())
    })
    it('exports tables a caller cannot change', () => {
        for (const list of [CHECK_LEVELS, OUTCOME_WORDS, EVIDENCE_SCOPE_BASES, SCREEN_BASES]) expect(Object.isFrozen(list)).toBe(true)
    })
    it('refuses an unknown basis or level', () => {
        expect(() => levelForBasis('screenshot')).toThrow(/unknown basis/)
        expect(() => levelForBasis('hasOwnProperty')).toThrow(/unknown basis/)
        expect(() => levelForBasis(null)).toThrow(/unknown basis/)
        expect(() => evidenceScopeOutcomeWord('sort_of_checked')).toThrow(/unknown check level/)
        expect(() => evidenceScopeOutcomeWord('separate_session', null, { minimum: 'nope' })).toThrow(/unknown check level/)
    })
    it('gives the word outcome_word gives', () => {
        const w = evidenceScopeOutcomeWord
        expect(w('separate_session', 'fresh_reload')).toBe('VERIFIED')
        expect(w('same_screen', 'post_save_screen')).toBe('VERIFIED')
        expect(w('reopened', 'reopened_record')).toBe('VERIFIED')
        expect(w('system_of_record', 'db_frame')).toBe('VERIFIED')
        // A regulated policy raises the minimum; below it, never VERIFIED.
        expect(w('separate_session', 'fresh_reload', { minimum: 'system_of_record' })).toBe('RECORDED')
        expect(w('same_screen', 'post_save_screen', { minimum: 'separate_session', attested: true })).toBe('ATTESTED')
        // No basis fails closed.
        expect(w('separate_session')).toBe('RECORDED')
        expect(w('separate_session', null, { attested: true })).toBe('ATTESTED')
        expect(w('unchecked')).toBe('RECORDED')
        expect(w('counterparty_confirmed')).toBe('CONFIRMED')
        expect(w('system_of_record', 'system_api', { confirmed: false })).toBe('RECORDED')
        expect(w('system_of_record', 'system_api', { confirmed: false, attested: true })).toBe('ATTESTED')
        // A basis that names another level is a producer bug.
        expect(() => w('reopened', 'fresh_reload')).toThrow(/does not reach level/)
        expect(() => w('system_of_record', 'fresh_reload')).toThrow(/does not reach level/)
        // Never SHOWN, the word only older receipts carry.
        for (const level of CHECK_LEVELS)
            for (const basis of [null, ...EVIDENCE_SCOPE_BASES.filter((b) => levelForBasis(b) === level)])
                for (const confirmed of [true, false]) expect(w(level, basis, { confirmed })).not.toBe('SHOWN')
    })
})

// A receipt over this test's own report, signed by a fresh key, from a valid
// vector's statement with its report.json subject replaced.
const { privateKey, publicKey } = generateKeyPairSync('ed25519')
const pubRaw = publicKey.export({ format: 'der', type: 'spki' }).subarray(12)
const keyId = `seal-ed25519-${createHash('sha256').update(pubRaw).digest('hex').slice(0, 16)}`
const ownKeys = { schema: REGISTRY_SCHEMA, keys: [{ key_id: keyId, public_key: pubRaw.toString('base64'), role: 'this_computer', status: 'active' }] }
function signedOver(report) {
    const base = JSON.parse(Buffer.from(vector('customer-key.json').document.payload, 'base64').toString('utf8'))
    const digest = createHash('sha256').update(report).digest('hex')
    const statement = { ...base, subject: [{ name: 'report.json', digest: { sha256: digest } }] }
    const payload = Buffer.from(canonicalJson(statement), 'utf8')
    return {
        payloadType: PAYLOAD_TYPE,
        payload: payload.toString('base64'),
        signatures: [{ keyid: keyId, sig: sign(null, Buffer.from(pae(PAYLOAD_TYPE, payload)), privateKey).toString('base64') }],
    }
}

describe('checkReceipt on a record/run/v1 receipt', () => {
    const report = new TextEncoder().encode('{"run_id": "synthetic"}\n')
    const sealText = JSON.stringify(signedOver(report))

    it('takes the receipt path and checks the report it names', async () => {
        const r = await checkReceipt({ report, sealText }, ownKeys)
        expect(r, r.reason).toMatchObject({ ok: true, reason: null, format: 'record/run/v1', steps: [], signerLines: ['Signed by this computer'] })
        expect(r.subject.sha256).toBe(createHash('sha256').update(report).digest('hex'))
    })
    it('fails a report the receipt does not name', async () => {
        const r = await checkReceipt({ report: new Uint8Array([1, 2, 3]), sealText }, ownKeys)
        expect(r).toMatchObject({ ok: false, reason: 'subject_mismatch', format: 'record/run/v1' })
    })
    it("passes on the verifier's refusal", async () => {
        const bad = await checkReceipt({ report, sealText: JSON.stringify(vector('unknown-signer.json').document) }, registry)
        expect(bad.reason).toBe('unknown_signer')
        expect(bad.signerLines).toEqual(['Not verified: unknown signer'])
    })
    it('fails closed on a required check the receipt path cannot make', async () => {
        expect(await checkReceipt({ report, sealText }, ownKeys, { requireAuthorization: true })).toMatchObject({ ok: false, reason: 'auth_missing' })
        expect(await checkReceipt({ report, sealText }, ownKeys, { requireAnchor: true })).toMatchObject({ ok: false, reason: 'anchor_missing' })
        const forged = await checkReceipt({ report, sealText, anchorText: '{}' }, ownKeys, { requireAnchor: true })
        expect(forged.ok).toBe(false)
        expect(forged.reason).toMatch(/^anchor_/)
    })
    it('leaves an older seal to the older path', async () => {
        const r = await checkReceipt({ report, sealText: '{"schema": "openadapt.local-seal/v1"}' }, ownKeys)
        expect(r.format).toBeUndefined()
        expect(r).toMatchObject({ ok: false, reason: 'malformed' })
    })
})

describe("the emblem's light theme", () => {
    it('ships in styles.css, so the site needs no host stylesheet for it', async () => {
        // dist/styles.css as scripts/build.mjs builds it.
        const result = await esbuild.build({
            entryPoints: [join(here, '..', 'src', 'index.js')],
            bundle: true,
            write: false,
            outdir: join(here, 'out'),
            format: 'esm',
            platform: 'neutral',
            jsx: 'automatic',
            loader: { '.module.css': 'local-css', '.js': 'jsx' },
            external: ['react', 'react/jsx-runtime', 'react-dom', '@openadapt/program-graph'],
            logLevel: 'silent',
        })
        const css = result.outputFiles.find((f) => f.path.endsWith('.css')).text
        for (const selector of [
            "[data-theme=light] .SealEmblem_emblem {",
            "[data-theme=light] .SealEmblem_emblem[data-tone=halt] {",
            "[data-theme=light] .SealEmblem_emblem:hover {",
            "[data-theme=light] .SealEmblem_emblem[data-size=lg] {",
            "[data-theme=light] .SealEmblem_emblem[data-size=lg] .SealEmblem_words b {",
            "[data-theme=light] .SealEmblem_kicker,",
            "[data-theme=light] .SealEmblem_words em {",
            "[data-theme=light] .SealEmblem_words small {",
        ])
            expect(css).toContain(selector)
        expect(css).toMatch(/\[data-theme=light\] \.SealEmblem_emblem \{[^}]*--tone: var\(--oa-verified, #0b7a5a\)/)
        expect(css).toMatch(/\[data-theme=light\] \.SealEmblem_emblem\[data-tone=halt\] \{[^}]*--tone: var\(--oa-stopped, #9a5b0a\)/)
    })
})
