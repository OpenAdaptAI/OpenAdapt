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
        const keys = Object.keys(obj).filter((k) => obj[k] !== undefined).sort(byCodePoint)
        return `{${keys.map((k) => `${asciiString(k)}:${canonicalJson(obj[k])}`).join(',')}}`
    }
    throw new TypeError(`canonical JSON cannot hold a ${typeof value}`)
}

/**
 * Python sorts dict keys by code point; JavaScript's default sort compares
 * UTF-16 code units, which puts U+10000 before U+E000.
 */
function byCodePoint(a: string, b: string): number {
    const x = [...a]
    const y = [...b]
    for (let i = 0; i < Math.min(x.length, y.length); i++) {
        const d = (x[i] as string).codePointAt(0)! - (y[i] as string).codePointAt(0)!
        if (d !== 0) return d
    }
    return x.length - y.length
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
 * Python's `str.casefold()` on NFKC text. `toLowerCase` alone misses the
 * letters whose fold differs from their lower case (German ß folds to "ss",
 * final sigma to σ); upper-casing first and lower-casing again catches those.
 * Cherokee folds to its capital letters, and dotless ı stays as it is.
 */
export function casefold(text: string): string {
    let out = ''
    for (const ch of text.normalize('NFKC').toLowerCase()) {
        const cp = ch.codePointAt(0) as number
        if ((cp >= 0xab70 && cp <= 0xabbf) || (cp >= 0x13f8 && cp <= 0x13fd)) out += ch.toUpperCase()
        else if (cp === 0x131) out += ch
        else out += ch.toUpperCase().toLowerCase()
    }
    return out
}

// The characters Python's `str.split()` splits on. JavaScript's `\s` also
// matches U+FEFF and misses U+001C..U+001F and U+0085.
const PY_SPACE = /[\t\n\v\f\r\x1c-\x1f \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/

// Code points whose NFKC or case-folding changed between Unicode 15.1
// (Python 3.12/3.13) and Unicode 16.0 (Node 22 / Python 3.14). Rejecting
// them prevents Node and Python workers from hashing the same string ID
// to different lease keys.
const UNICODE_VERSION_AMBIGUOUS: readonly [number, number][] = [
    [0x1c89, 0x1c89],
    [0xa7cb, 0xa7cc],
    [0xa7ce, 0xa7ce],
    [0xa7d2, 0xa7d2],
    [0xa7d4, 0xa7d4],
    [0xa7da, 0xa7da],
    [0xa7dc, 0xa7dc],
    [0xa7f1, 0xa7f1],
    [0x10d50, 0x10d65],
    [0x16ea0, 0x16eb8],
    [0x1ccd6, 0x1ccf9],
]

function isVersionAmbiguous(cp: number): boolean {
    for (const [lo, hi] of UNICODE_VERSION_AMBIGUOUS) {
        if (cp >= lo && cp <= hi) return true
    }
    return false
}

/**
 * One stable key for a work item, as Python's `canonical_item_key` builds it:
 * each string part NFKC-normalized, case-folded and with whitespace runs
 * collapsed, empty parts dropped, joined with `|` (or `json:[...]` when a
 * multi-part key contains `|` or starts with `json:` so boundaries never
 * collide while single-part calls stay idempotent).
 *
 * Non-string parts (such as JSON numbers `42.0` vs `42` or `0.000001` vs
 * `1e-06`) and Unicode code points whose case-folding differs across Python
 * 3.12 (Unicode 15.1) and Node 22 (Unicode 16.0) are rejected with
 * `TypeError`, so Python and TypeScript workers never claim separate leases
 * on the same record.
 */
export function canonicalItemKey(...parts: readonly (string | null | undefined)[]): string {
    const out: string[] = []
    for (const part of parts) {
        if (part === null || part === undefined) continue
        if (typeof part !== 'string') {
            throw new TypeError(
                `canonicalItemKey requires string parts (got ${typeof part}); pass numeric IDs as strings so Python and TypeScript compute the same lease key`,
            )
        }
        for (const ch of part) {
            const cp = ch.codePointAt(0) as number
            if (isVersionAmbiguous(cp)) {
                throw new TypeError(
                    `canonicalItemKey rejected U+${cp.toString(16).toUpperCase().padStart(4, '0')} because its case-folding differs across Unicode 15.1 and 16.0 runtimes`,
                )
            }
        }
        const text = casefold(part).split(PY_SPACE).filter(Boolean).join(' ')
        if (text) out.push(text)
    }
    if (out.length > 1 && (out.some((p) => p.includes('|')) || out[0]?.startsWith('json:'))) {
        return `json:${JSON.stringify(out)}`
    }
    return out.join('|')
}

/** Text compared the way a person reads it: NFKC, lower case, single spaces. */
export function normalizeText(text: string): string {
    return text.normalize('NFKC').toLowerCase().split(/\s+/).filter(Boolean).join(' ')
}
