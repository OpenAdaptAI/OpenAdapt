import { createHash } from 'node:crypto'

/**
 * The bytes Python's `json.dumps(value, sort_keys=True, separators=(",", ":"),
 * ensure_ascii=True)` writes, so a digest or signature made here checks in
 * `openadapt.wrap_sdk` and the other way round.
 *
 * Keys are sorted, there is no whitespace, and every character outside
 * printable ASCII is written as a lowercase `\uXXXX` escape. Integers match
 * Python exactly. A float that happens to be whole (Python `1.0`) cannot be
 * told apart from an integer in JavaScript, so receipts carry no floats.
 */
export function canonicalJson(value: unknown): string {
    if (value === null || value === undefined) return 'null'
    if (typeof value === 'boolean') return value ? 'true' : 'false'
    if (typeof value === 'number') {
        if (!Number.isFinite(value)) throw new TypeError('canonical JSON has no NaN or Infinity')
        return JSON.stringify(value)
    }
    if (typeof value === 'string') return asciiString(value)
    if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`
    if (typeof value === 'object') {
        const obj = value as Record<string, unknown>
        const keys = Object.keys(obj).filter((k) => obj[k] !== undefined).sort()
        return `{${keys.map((k) => `${asciiString(k)}:${canonicalJson(obj[k])}`).join(',')}}`
    }
    throw new TypeError(`canonical JSON cannot hold a ${typeof value}`)
}

function asciiString(text: string): string {
    // JSON.stringify already escapes quotes, backslashes, control characters
    // and lone surrogates; Python also escapes DEL and everything above it.
    return JSON.stringify(text).replace(
        /[\u007f-￿]/g,
        (ch) => `\\u${ch.charCodeAt(0).toString(16).padStart(4, '0')}`,
    )
}

export function sha256Hex(data: string | Uint8Array): string {
    return createHash('sha256').update(data).digest('hex')
}

/**
 * One stable key for a work item, as Python's `canonical_item_key` builds it:
 * each part NFKC-normalized, lower-cased and with whitespace runs collapsed,
 * empty parts dropped, joined with `|`. JavaScript has no `casefold`, so a few
 * letters (German ß, for one) can key differently from Python.
 */
export function canonicalItemKey(...parts: unknown[]): string {
    const out: string[] = []
    for (const part of parts) {
        if (part === null || part === undefined) continue
        const text = String(part).normalize('NFKC').toLowerCase().split(/\s+/).filter(Boolean).join(' ')
        if (text) out.push(text)
    }
    return out.join('|')
}

/** Text compared the way a person reads it: NFKC, lower case, single spaces. */
export function normalizeText(text: string): string {
    return text.normalize('NFKC').toLowerCase().split(/\s+/).filter(Boolean).join(' ')
}
