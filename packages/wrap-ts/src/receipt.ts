import {
    createPrivateKey,
    createPublicKey,
    generateKeyPairSync,
    sign,
    verify,
    type KeyObject,
} from 'node:crypto'

import { canonicalJson, sha256Hex } from './canonical.js'

/**
 * Receipts use the wire format of Python's `openadapt.wrap` receipts, so
 * `openadapt.wrap_sdk.verify_wrap_receipt` checks one written here and
 * `verifyReceipt` checks one written there.
 */
export const RECEIPT_SCHEMA = 'openadapt.wrap_receipt/v1'
export const SIGNING_DOMAIN = 'openadapt.wrap_receipt/v1\n'

export type ReceiptOutcome = 'confirmed' | 'refuted' | 'uncertain' | 'blocked' | 'unchecked'
export type CheckedHow =
    | 'caller_check'
    | 'same_screen'
    | 'reopened'
    | 'separate_session'
    | 'system_of_record'
    | 'unchecked'

/** The fields the digest and signature cover. */
export interface ReceiptPayload {
    schema: string
    outcome: ReceiptOutcome
    checked_how: CheckedHow
    timestamp: string
    action: string
    request_key: string
    arguments_sha256: string
    dispatched: boolean
    replayed: boolean
    identity: Record<string, unknown>
    declared_by: Record<string, string>
    reason: string
    contract_receipt_sha256: string | null
}

/**
 * A receipt as written to disk. `integrity`, `signed`, `key_id` and
 * `key_fingerprint` are labels outside the signed payload; a verifier
 * decides "signed" only by checking the signature against a key it trusts.
 */
export interface Receipt extends ReceiptPayload {
    sha256: string
    signature: string | null
    public_key: string | null
    integrity: 'ed25519' | 'digest_only'
    signed: boolean
    key_id: string | null
    key_fingerprint: string | null
}

export type SigningKey = KeyObject | string

export interface KeyPairPem {
    privateKeyPem: string
    publicKeyPem: string
}

/** A new Ed25519 key pair as PEM strings (PKCS#8 private, SPKI public). */
export function generateSigningKey(): KeyPairPem {
    const { privateKey, publicKey } = generateKeyPairSync('ed25519')
    return {
        privateKeyPem: privateKey.export({ type: 'pkcs8', format: 'pem' }).toString(),
        publicKeyPem: publicKey.export({ type: 'spki', format: 'pem' }).toString(),
    }
}

/**
 * Load and check an Ed25519 private key for signing. Throws when it is not
 * one, so a caller can find a bad key before anything is saved.
 */
export function loadSigningKey(key: SigningKey): KeyObject {
    let priv: KeyObject
    try {
        priv = typeof key === 'string' ? createPrivateKey(key) : key
    } catch (err) {
        throw new TypeError(`signingKey can't be read: ${(err as Error).message.split('\n')[0]}`)
    }
    if (!priv || typeof priv !== 'object' || priv.type !== 'private') throw new TypeError('signingKey must be a private key')
    rawPublicKey(priv)
    return priv
}

/** The raw 32-byte Ed25519 public key. */
export function rawPublicKey(key: KeyObject): Buffer {
    const pub = key.type === 'private' ? createPublicKey(key) : key
    const jwk = pub.export({ format: 'jwk' })
    if (jwk.crv !== 'Ed25519' || typeof jwk.x !== 'string') throw new TypeError('not an Ed25519 key')
    return Buffer.from(jwk.x, 'base64url')
}

/** `seal-ed25519-<first 16 hex of SHA-256(raw public key)>`, the id `openadapt verify` pins. */
export function keyId(key: KeyObject | string): string {
    const pub = typeof key === 'string' ? createPublicKey(key) : key
    return `seal-ed25519-${sha256Hex(rawPublicKey(pub)).slice(0, 16)}`
}

function payloadOf(data: ReceiptPayload): ReceiptPayload {
    return {
        schema: data.schema,
        outcome: data.outcome,
        checked_how: data.checked_how,
        timestamp: data.timestamp,
        action: data.action,
        request_key: data.request_key,
        arguments_sha256: data.arguments_sha256,
        dispatched: data.dispatched,
        replayed: data.replayed,
        identity: data.identity ?? {},
        declared_by: data.declared_by ?? {},
        reason: data.reason ?? '',
        contract_receipt_sha256: data.contract_receipt_sha256 ?? null,
    }
}

export interface ReceiptFields {
    outcome: ReceiptOutcome
    checkedHow: CheckedHow
    action: string
    requestKey: string
    argumentsSha256: string
    dispatched: boolean
    replayed?: boolean
    identity?: Record<string, unknown>
    declaredBy?: Record<string, string>
    reason?: string
    contractReceiptSha256?: string | null
    timestamp?: string
}

/**
 * Build a receipt. With `signingKey` it is signed with Ed25519 over
 * `SIGNING_DOMAIN + canonical payload`; without one it carries only a SHA-256
 * digest (`integrity: "digest_only"`), which shows it is intact but not who
 * wrote it.
 */
export function buildReceipt(fields: ReceiptFields, signingKey?: SigningKey): Receipt {
    const payload: ReceiptPayload = {
        schema: RECEIPT_SCHEMA,
        outcome: fields.outcome,
        checked_how: fields.checkedHow,
        timestamp: fields.timestamp ?? new Date().toISOString(),
        action: fields.action,
        request_key: fields.requestKey,
        arguments_sha256: fields.argumentsSha256,
        dispatched: fields.dispatched,
        replayed: fields.replayed ?? false,
        identity: fields.identity ?? {},
        declared_by: fields.declaredBy ?? {},
        reason: fields.reason ?? '',
        contract_receipt_sha256: fields.contractReceiptSha256 ?? null,
    }
    const canonical = canonicalJson(payload)
    const receipt: Receipt = {
        ...payload,
        sha256: sha256Hex(canonical),
        signature: null,
        public_key: null,
        integrity: 'digest_only',
        signed: false,
        key_id: null,
        key_fingerprint: null,
    }
    if (signingKey === undefined) return receipt
    const priv = loadSigningKey(signingKey)
    const raw = rawPublicKey(priv)
    const fingerprint = sha256Hex(raw)
    receipt.signature = sign(null, Buffer.from(SIGNING_DOMAIN + canonical, 'utf8'), priv).toString('base64')
    receipt.public_key = raw.toString('hex')
    receipt.integrity = 'ed25519'
    receipt.signed = true
    receipt.key_id = `seal-ed25519-${fingerprint.slice(0, 16)}`
    receipt.key_fingerprint = fingerprint
    return receipt
}

export type ReceiptCheckReason = 'signed' | 'unsigned' | 'bad_signature' | 'bad_digest' | 'malformed'

export interface ReceiptCheck {
    ok: boolean
    reason: ReceiptCheckReason
    detail: string
}

/** A public key you trust: a KeyObject, SPKI PEM, or the 64-hex raw key a receipt's `public_key` uses. */
export type TrustedKey = KeyObject | string

/** Load a trusted Ed25519 public key. Throws when it isn't one. */
export function loadPublicKey(key: TrustedKey): KeyObject {
    let pub: KeyObject
    if (typeof key === 'string' && /^[0-9a-fA-F]{64}$/.test(key.trim())) {
        pub = createPublicKey({ key: { kty: 'OKP', crv: 'Ed25519', x: Buffer.from(key.trim(), 'hex').toString('base64url') }, format: 'jwk' })
    } else if (typeof key === 'string') {
        pub = createPublicKey(key)
    } else {
        pub = key.type === 'private' ? createPublicKey(key) : key
    }
    rawPublicKey(pub)
    return pub
}

/**
 * Check a receipt against the public keys you trust (one or a list), and say
 * why it does or does not verify. The key the receipt carries is never used:
 * anyone can sign with a key they made and attach it.
 */
export function checkReceipt(receipt: unknown, trustedKeys: TrustedKey | readonly TrustedKey[]): ReceiptCheck {
    if (!receipt || typeof receipt !== 'object' || Array.isArray(receipt)) {
        return { ok: false, reason: 'malformed', detail: 'a receipt is an object' }
    }
    const data = receipt as Receipt
    if (data.schema !== RECEIPT_SCHEMA) {
        return { ok: false, reason: 'malformed', detail: `schema is not ${RECEIPT_SCHEMA}` }
    }
    if (typeof data.sha256 !== 'string' || data.sha256.length !== 64) {
        return { ok: false, reason: 'malformed', detail: 'no sha256 digest' }
    }
    let canonical: string
    try {
        canonical = canonicalJson(payloadOf(data))
    } catch (err) {
        return { ok: false, reason: 'malformed', detail: (err as Error).message }
    }
    if (sha256Hex(canonical) !== data.sha256) {
        return { ok: false, reason: 'bad_digest', detail: "the digest doesn't match the receipt" }
    }
    if (typeof data.signature !== 'string' || !data.signature) {
        return { ok: false, reason: 'unsigned', detail: 'the receipt has no signature' }
    }
    if (!/^[A-Za-z0-9+/]+={0,2}$/.test(data.signature)) {
        return { ok: false, reason: 'malformed', detail: "the signature isn't base64" }
    }
    const list: readonly TrustedKey[] = Array.isArray(trustedKeys) ? trustedKeys : [trustedKeys as TrustedKey]
    let keys: KeyObject[]
    try {
        keys = list.map(loadPublicKey)
    } catch {
        return { ok: false, reason: 'malformed', detail: 'a trusted key is not an Ed25519 public key' }
    }
    if (keys.length === 0) return { ok: false, reason: 'bad_signature', detail: 'no trusted key was given' }
    const message = Buffer.from(SIGNING_DOMAIN + canonical, 'utf8')
    const signature = Buffer.from(data.signature, 'base64')
    for (const pub of keys) {
        if (verify(null, message, pub, signature)) return { ok: true, reason: 'signed', detail: keyId(pub) }
    }
    return { ok: false, reason: 'bad_signature', detail: "the signature doesn't match a trusted key" }
}

/** True only when the receipt's signature verifies against one of `trustedKeys`. Works offline. */
export function verifyReceipt(receipt: unknown, trustedKeys: TrustedKey | readonly TrustedKey[]): boolean {
    return checkReceipt(receipt, trustedKeys).ok
}
