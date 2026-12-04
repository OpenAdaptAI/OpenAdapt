import { createHmac, randomBytes } from 'node:crypto'

/**
 * A masked copy of a page for a repair agent that must never see field values.
 *
 * `maskHtmlForRepair(html, values)` keeps the page's structure (tag names,
 * attribute names, the order and nesting of elements) and replaces every word
 * in text and in attribute values with a placeholder like `SYM_1A2B3C4D`. Common
 * form words ("save", "email", "button") stay readable so a repair agent can
 * find a control by its label. A word that is part of any value in `values` is
 * always replaced, even when it is a common form word. Script and style bodies
 * and comments are dropped.
 *
 * Placeholders come from an HMAC with a key made for this one mask, so the same
 * word gets the same placeholder within one page and a different one next
 * time. `unmask(text)` turns placeholders in an answer (a selector the agent
 * proposes) back into the original words.
 *
 * This mirrors the Python kernel's zero-PHI structural twin
 * (`openadapt_kernel.zero_phi_repair`, `egress_guard.symbolize_html`).
 */
export interface MaskedPage {
    /** The page with every non-UI word replaced by a placeholder. */
    html: string
    /** Replace placeholders in `text` with the words they stand for. */
    unmask(text: string): string
    /** Mask more text (a selector, an error message) with the same placeholders. */
    mask(text: string): string
}

// The Python kernel's _FROZEN_UI_VOCAB.
const UI_VOCAB: ReadonlySet<string> = new Set(
    (
        'add advanced all amount and apply auth authorization back bind body button cancel ' +
        'categories category check checkbox choose claim clear close code confirm continue ' +
        'cookbook cookbooks coverage create date days deductible delete description detail ' +
        'details dialog disabled dob due edit email enable enabled error field filter filters ' +
        'first form hide home households id in inbox input is item items label labels last list ' +
        'login main member memo menu modal name new next no note notes number of ok one open ' +
        'option options or other outpatient overview page password phone plan policy previous ' +
        'primary priority project projects public publish query quote radio recipe recipes ref ' +
        'reference remove request required reset review row rule rules save search select send ' +
        'set settings show sign slug state status step submit tab tag tags task tasks team teams ' +
        'text textarea tier title to toggle type up upcoming update user username value view yes'
    ).split(' '),
)

const PLACEHOLDER = /SYM_[0-9A-F]{8}/g
const WORD = /SYM_[0-9A-F]{8}|[\p{L}\p{M}\p{N}_]+/gu
const DROPPED = /<!--[\s\S]*?-->|<(script|style)\b[^>]*>[\s\S]*?<\/\1\s*>/gi
const TAG = /<[^>]*>/g
const ATTR_VALUE = /(=\s*)(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))/g

export function maskHtmlForRepair(html: string, values: readonly string[] = []): MaskedPage {
    const key = randomBytes(32)
    const secret = new Set<string>()
    for (const v of values) for (const w of String(v).match(WORD) ?? []) secret.add(w.toLowerCase())
    const toSym = new Map<string, string>()
    const toRaw = new Map<string, string>()

    const symbol = (word: string): string => {
        if (/^SYM_[0-9A-F]{8}$/.test(word) && toRaw.has(word)) return word
        const low = word.toLowerCase()
        if (UI_VOCAB.has(low) && !secret.has(low)) return word
        const known = toSym.get(word)
        if (known) return known
        const sym = `SYM_${createHmac('sha256', key).update(word, 'utf8').digest('hex').slice(0, 8).toUpperCase()}`
        // Two words on one page with the same 32-bit tag would unmask wrong.
        if (toRaw.has(sym)) throw new Error('placeholder collision; refusing to mask this page')
        toSym.set(word, sym)
        toRaw.set(sym, word)
        return sym
    }
    const maskText = (text: string): string => text.replace(WORD, symbol)
    const maskTag = (tag: string): string => {
        const name = /^<\/?\s*[A-Za-z][\w:-]*/.exec(tag)?.[0] ?? '<'
        const rest = tag.slice(name.length).replace(ATTR_VALUE, (_m, eq: string, dq?: string, sq?: string, bare?: string) => {
            if (dq !== undefined) return `${eq}"${maskText(dq)}"`
            if (sq !== undefined) return `${eq}'${maskText(sq)}'`
            return `${eq}${maskText(bare ?? '')}`
        })
        return name + rest
    }

    const stripped = String(html).replace(DROPPED, '')
    let out = ''
    let last = 0
    for (const m of stripped.matchAll(TAG)) {
        out += maskText(stripped.slice(last, m.index)) + maskTag(m[0])
        last = (m.index ?? 0) + m[0].length
    }
    out += maskText(stripped.slice(last))

    return {
        html: out,
        mask: maskText,
        unmask: (text: string) => String(text).replace(PLACEHOLDER, (sym) => toRaw.get(sym) ?? sym),
    }
}

/** What `onDriftRepair` gets when a replayed step's selector no longer matches. Holds no field values. */
export interface DriftRepairRequest {
    workflowId: string
    app: string
    stepIndex: number
    op: 'goto' | 'fill' | 'click'
    /** The selector that failed, masked. */
    target: string
    /** For a fill: the parameter name the value comes from (never the value). */
    param: string | null
    /** The driver's error, masked. */
    error: string
    /** The page now, masked by `maskHtmlForRepair`. */
    maskedHtml: string
}
