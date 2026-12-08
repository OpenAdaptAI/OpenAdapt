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

// Printable ASCII plus ASCII whitespace only: guarantees identical NFKC,
// case-folding, and whitespace splitting across every Unicode, Node, and
// Python runtime (including arbitrary combining sequences).
const ASCII_KEY_CHARS = /^[\t\n\v\f\r\x20-\x7e]*$/

/**
 * One stable key for a work item, as Python's `canonical_item_key` builds it:
 * each ASCII string part lower-cased and with ASCII whitespace runs collapsed,
 * empty parts dropped, joined with `|`.
 *
 * Non-string parts (such as JSON numbers `42.0` vs `42` or `0.000001` vs
 * `1e-06`), non-ASCII characters (whose NFKC/NFC/casefold rules vary across
 * Node and Python Unicode versions), and `|` inside any component of a
 * multi-part key (which would collide component boundaries without changing
 * the existing `|` wire format) are rejected with `TypeError` so Python,
 * TypeScript, and older workers always share one authoritative lease key.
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
        if (!ASCII_KEY_CHARS.test(part)) {
            throw new TypeError(
                'canonicalItemKey requires ASCII string parts so Python and TypeScript runtimes always compute identical lease digests',
            )
        }
        const text = part.toLowerCase().split(PY_SPACE).filter(Boolean).join(' ')
        if (parts.length > 1 && text.includes('|')) {
            throw new TypeError('canonicalItemKey multi-part components may not contain "|"')
        }
        if (text) out.push(text)
    }
    if (parts.length > 1 && out[0]?.startsWith('json:')) {
        throw new TypeError('canonicalItemKey multi-part keys may not start with "json:"')
    }
    return out.join('|')
}

/** Text compared the way a person reads it: NFKC, lower case, single spaces. */
export function normalizeText(text: string): string {
    return text.normalize('NFKC').toLowerCase().split(/\s+/).filter(Boolean).join(' ')
}
