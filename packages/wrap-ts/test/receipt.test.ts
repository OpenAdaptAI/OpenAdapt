import assert from 'node:assert/strict'
import { test } from 'node:test'

import {
    buildReceipt,
    canonicalJson,
    checkReceipt,
    generateSigningKey,
    keyId,
    verifyReceipt,
    type Receipt,
    type ReceiptFields,
} from '../src/index.js'
import { pythonSkip, runPython } from './python.js'

const FIELDS: ReceiptFields = {
    outcome: 'confirmed',
    checkedHow: 'same_screen',
    action: 'auto_compile:new-contact',
    requestKey: 'a'.repeat(64),
    argumentsSha256: 'b'.repeat(64),
    dispatched: true,
    identity: { item_key: 'zoë', agent_calls: 0 },
    reason: 'saved — café',
}

const CROSS: ReceiptFields = {
    outcome: 'confirmed',
    checkedHow: 'same_screen',
    action: 'auto_compile:new-contact',
    requestKey: 'a'.repeat(64),
    argumentsSha256: 'b'.repeat(64),
    dispatched: true,
    identity: {
        workflow_id: 'new-contact',
        item_key: 'zoë|émile',
        nested: { list: [1, 2, { k: 'ß ✓ 😀' }], none: null },
        agent_calls: 0,
    },
    declaredBy: { workflow_id: 'caller' },
    reason: 'saved and checked — naïve café 😀\nline two',
    contractReceiptSha256: 'c'.repeat(64),
    timestamp: '2026-12-04T13:04:10.482144Z',
}

// Python signs with its own code and a key made for this test run. No key is stored in the repository.
const PY_SIGN = `
import json, sys
from openadapt import wrap_sdk as w
args = json.load(sys.stdin)
w._utc_now_iso = lambda: args["timestamp"]
f = args["fields"]
r = w._build_receipt(
    outcome=w.WrapOutcome(f["outcome"]), checked_how=f["checked_how"], action=f["action"],
    request_key=f["request_key"], arguments_sha256=f["arguments_sha256"], dispatched=f["dispatched"],
    identity=f["identity"], declared_by=f["declared_by"], reason=f["reason"],
    contract_receipt_sha256=f["contract_receipt_sha256"], signing_key=args["private_key_pem"],
)
print(json.dumps(r.to_dict()))
`

const PY_VERIFY = `
import json, sys
from openadapt import wrap_sdk as w
args = json.load(sys.stdin)
print(json.dumps([w.verify_wrap_receipt(r, trusted_keys=[args["public_key_pem"]]) for r in args["receipts"]]))
`

function pythonReceipt(privateKeyPem: string): Receipt {
    return runPython(PY_SIGN, {
        timestamp: CROSS.timestamp,
        private_key_pem: privateKeyPem,
        fields: {
            outcome: CROSS.outcome,
            checked_how: CROSS.checkedHow,
            action: CROSS.action,
            request_key: CROSS.requestKey,
            arguments_sha256: CROSS.argumentsSha256,
            dispatched: CROSS.dispatched,
            identity: CROSS.identity,
            declared_by: CROSS.declaredBy,
            reason: CROSS.reason,
            contract_receipt_sha256: CROSS.contractReceiptSha256,
        },
    }) as Receipt
}

test("a receipt signed by Python's openadapt.wrap_sdk verifies offline, and matches ours byte for byte", { skip: pythonSkip }, () => {
    const keys = generateSigningKey()
    const receipt = pythonReceipt(keys.privateKeyPem)
    assert.deepEqual(checkReceipt(receipt, keys.publicKeyPem), { ok: true, reason: 'signed', detail: receipt.key_id })
    assert.equal(keyId(keys.publicKeyPem), receipt.key_id)
    // The raw hex key works too, as long as you got it from somewhere you trust.
    assert.ok(verifyReceipt(receipt, receipt.public_key as string))
    // Same key, fields and timestamp give the same receipt: Ed25519 signatures are deterministic.
    assert.deepEqual({ ...buildReceipt(CROSS, keys.privateKeyPem) }, { ...receipt })
})

test("a receipt signed here verifies in Python's openadapt.wrap_sdk; a changed or foreign one does not", { skip: pythonSkip }, () => {
    const keys = generateSigningKey()
    const receipt = buildReceipt(CROSS, keys.privateKeyPem)
    const verdicts = runPython(PY_VERIFY, {
        public_key_pem: keys.publicKeyPem,
        receipts: [receipt, { ...receipt, outcome: 'refuted' }, buildReceipt(CROSS, generateSigningKey().privateKeyPem)],
    })
    assert.deepEqual(verdicts, [true, false, false])
})

test('a changed field, a wrong key, or a missing signature does not verify', () => {
    const keys = generateSigningKey()
    const pem = keys.publicKeyPem
    const receipt = buildReceipt(CROSS, keys.privateKeyPem)
    assert.equal(checkReceipt({ ...receipt, outcome: 'refuted' }, pem).reason, 'bad_digest')
    assert.equal(checkReceipt({ ...receipt, identity: { ...receipt.identity, agent_calls: 3 } }, pem).reason, 'bad_digest')

    const other = generateSigningKey()
    assert.equal(checkReceipt(receipt, other.publicKeyPem).reason, 'bad_signature')
    assert.equal(checkReceipt(receipt, [other.publicKeyPem, pem]).ok, true, 'any trusted key in the list')

    // Re-signing with your own key and attaching it doesn't help: the attached key is never trusted.
    const forged = buildReceipt({ ...FIELDS, outcome: 'confirmed' }, other.privateKeyPem)
    assert.equal(checkReceipt(forged, pem).reason, 'bad_signature')

    const unsigned = buildReceipt(FIELDS)
    assert.equal(unsigned.integrity, 'digest_only')
    assert.equal(checkReceipt(unsigned, pem).reason, 'unsigned')
    assert.equal(checkReceipt({ ...receipt, schema: 'x' }, pem).reason, 'malformed')
    assert.equal(checkReceipt(receipt, 'not a key').reason, 'malformed')
})

test('a receipt signed here verifies here, through a JSON round trip', () => {
    const keys = generateSigningKey()
    const receipt = buildReceipt(FIELDS, keys.privateKeyPem)
    assert.equal(receipt.integrity, 'ed25519')
    assert.equal(receipt.key_id, keyId(keys.publicKeyPem))
    assert.ok(verifyReceipt(JSON.parse(JSON.stringify(receipt)), keys.publicKeyPem))
})

test("canonicalJson writes the bytes Python's json.dumps(sort_keys, compact, ensure_ascii) does", () => {
    // Expected string from Python 3: json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    const value = { b: [1, -2, true, null], a: 'zoë ß 😀\n\u007f"\\', c: { y: '', x: 0 } }
    assert.equal(canonicalJson(value), '{"a":"zo\\u00eb \\u00df \\ud83d\\ude00\\n\\u007f\\"\\\\","b":[1,-2,true,null],"c":{"x":0,"y":""}}')
})
