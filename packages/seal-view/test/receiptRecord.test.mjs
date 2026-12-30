// The shared record/run/v1 vectors (packages/types/tests/vectors/record-run-v1),
// checked by the viewer's verifier: the same answers as the Python verifier.
import { readFileSync, readdirSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { expect, test } from 'vitest'
import { canonicalJson, sha256Hex } from '../src/lib/localSeal.mjs'
import { WORKER_KINDS, verifyReceipt } from '../src/lib/receiptRecord.mjs'
import { jobSummary } from '../src/lib/sealSummary.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const dir = join(here, '..', '..', 'types', 'tests', 'vectors', 'record-run-v1')
const read = (name) => JSON.parse(readFileSync(join(dir, name), 'utf8'))
const registry = read('registry.json')
const names = readdirSync(dir).filter((n) => n.endsWith('.json') && !n.startsWith('registry') && n !== 'jcs.json' && !n.startsWith('chain-'))

test('the vector set is there', () => {
    for (const n of ['valid-job-binding.json', 'tampered-job-binding.json', 'invalid-job-binding.json']) expect(names).toContain(n)
    expect(names.length).toBeGreaterThanOrEqual(30)
})

for (const name of names) {
    test(`vector ${name}`, async () => {
        const v = read(name)
        if ('received' in v) return // the handoff-bytes check is the receiver's, not the viewer's
        const got = await verifyReceipt(v.document, registry, { openings: v.openings ?? null })
        const e = v.expected
        expect(got.ok, got.detail).toBe(e.ok)
        expect(got.reason).toBe(e.reason)
        expect(got.signerLines).toEqual(e.signer_lines)
        if (e.ok) {
            expect(got.outcome).toBe(e.outcome)
            expect(got.demo).toBe(e.demo)
            expect(got.disclosed).toEqual(e.disclosed)
            expect(got.confirmationLines).toEqual(e.confirmation_lines ?? [])
            expect(got.independent).toEqual(e.independent ?? [])
            expect(got.statement.predicate.job_binding).toEqual(e.job_binding)
            if (e.approval_line) expect(got.approvalLine).toBe(e.approval_line)
        }
    })
}

// Any byte of the binding edited after signing breaks the Ed25519 signature.
const EDITS = {
    job_digest: (v) => v.replace(/.$/, (c) => (c === '0' ? '1' : '0')),
    obligation_id: (v) => `${v}x`,
    attempt_id: (v) => `${v}x`,
    worker_kind: () => 'human',
}
for (const [field, edit] of Object.entries(EDITS)) {
    test(`an edited job_binding.${field} fails the signature`, async () => {
        const { document } = read('valid-job-binding.json')
        const statement = JSON.parse(Buffer.from(document.payload, 'base64').toString('utf8'))
        const jb = statement.predicate.job_binding
        jb[field] = edit(jb[field])
        const got = await verifyReceipt({ ...document, payload: Buffer.from(canonicalJson(statement)).toString('base64') }, registry)
        expect(got.reason).toBe('bad_signature')
    })
}

test('JavaScript computes the same job digests as Python', async () => {
    const { cases } = JSON.parse(readFileSync(join(dir, '..', 'job-spec-v1', 'cases.json'), 'utf8'))
    expect(cases.length).toBeGreaterThanOrEqual(2)
    const hash = async (text) => `sha256:${await sha256Hex(new TextEncoder().encode(text))}`
    for (const c of cases) {
        expect(canonicalJson(c.spec)).toBe(c.canonical)
        expect(await hash(canonicalJson(c.spec))).toBe(c.job_digest)
        expect(await hash(`${c.salt}:${c.job_digest}`)).toBe(c.salted_job_digest)
    }
})

test('the job summary is plain words, for every worker kind, and absent without a job', () => {
    const binding = read('valid-job-binding.json').expected.job_binding
    for (const worker_kind of WORKER_KINDS) {
        const rows = jobSummary({ ...binding, worker_kind })
        expect(rows.map((r) => r.label)).toEqual(['Worker', 'Work item', 'Attempt', 'Job fingerprint'])
        expect(rows[0].value).not.toContain('_')
        expect(rows[3]).toEqual({ label: 'Job fingerprint', value: binding.job_digest.slice(7, 19), title: binding.job_digest })
    }
    for (const none of [undefined, null, { ...binding, worker_kind: 'toString' }]) expect(jobSummary(none)).toBe(null)
})
