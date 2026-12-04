import { createHmac, randomBytes } from 'node:crypto'

/**
 * A masked copy of a page for a repair agent that must never see field values.
 *
 * `maskHtmlForRepair(html, values, { staticLabels })` keeps the page's
 * structure and replaces what the page holds with placeholders like
 * `SYM_1A2B3C4D`. In the attributes a selector is built from (`id`,
 * `name`, `class`, `for`), on any element, a word stays readable only when
 * it is one of `staticWords` (the words of the selectors in the caller's
 * code); every other word becomes a placeholder, since a page can build an
 * id or class from a record's data (`class="visit-outpatient"` on another
 * record's row or on a control rendered for it). Common form words ("email",
 * "tab") stay readable only in `type` and `role`, whose values HTML and ARIA
 * enumerate. Text a page
 * shows can be data even where it names a control (a row header or a
 * heading that holds another record's visit type), so the text of a label,
 * button, legend, heading or table header, and `aria-label` and
 * `placeholder`, stays readable only when it is exactly one of
 * `staticLabels` (label texts from the caller's code) and holds no word of
 * `values`; otherwise it is replaced whole, by one placeholder. Everything
 * else that can carry data is replaced whole too: every other attribute
 * value (`value`, `title`, `data-*`, ...) and every text run in any other
 * element (a list item, a table cell, another record's row), so no word or
 * symbol of it survives, UI word or not. Each value in `values`
 * is replaced wherever it appears verbatim, symbols included, before
 * anything else; a word that is part of one is always replaced, even a
 * common form word. Script and style elements and comments are dropped.
 *
 * Each tag is parsed (quotes and all) and written again from its parts.
 * Standard HTML tag, attribute and ARIA attribute names are kept; any other name (a custom
 * element, `data-patient-17`) is masked word by word like a selector, so an
 * identifier in a name doesn't leak either. Input the parser doesn't handle
 * (an unclosed tag, quote, comment or script, a processing instruction)
 * throws instead of passing anything through, and then no repair is asked
 * for.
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
    /** Mask a selector with the same placeholders: only `staticWords` stay readable. */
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

const HTML_TAGS: ReadonlySet<string> = new Set(
    (
        'a abbr address area article aside audio b base bdi bdo blockquote body br button canvas caption ' +
        'center cite code col colgroup data datalist dd del details dfn dialog div dl dt em embed fieldset ' +
        'figcaption figure font footer form h1 h2 h3 h4 h5 h6 head header hgroup hr html i iframe img input ' +
        'ins kbd label legend li link main map mark menu meta meter nav noscript object ol optgroup option ' +
        'output p param picture pre progress q rp rt ruby s samp search section select slot small source ' +
        'span strong sub summary sup table tbody td template textarea tfoot th thead time title tr track u ' +
        'ul var video wbr svg path g circle rect line polyline polygon ellipse text tspan use defs symbol'
    ).split(' '),
)

const HTML_ATTRS: ReadonlySet<string> = new Set(
    (
        'accept action alt autocomplete autofocus charset checked class cols colspan content contenteditable ' +
        'cx cy d dir disabled draggable enctype fill for form formaction height hidden href http-equiv id ' +
        'lang list max maxlength method min minlength multiple name novalidate pattern placeholder points r ' +
        'readonly rel required role rows rowspan selected size span src step stroke style tabindex target ' +
        'title type value viewbox width x y xmlns'
    ).split(' '),
)

// Standard ARIA attribute names (after `aria-`): kept, like HTML attribute names.
const ARIA_ATTRS: ReadonlySet<string> = new Set(
    (
        'activedescendant atomic autocomplete busy checked colcount colindex colspan controls current ' +
        'describedby description details disabled errormessage expanded flowto haspopup hidden invalid ' +
        'keyshortcuts label labelledby level live modal multiline multiselectable orientation owns ' +
        'placeholder posinset pressed readonly relevant required roledescription rowcount rowindex rowspan ' +
        'selected setsize sort valuemax valuemin valuenow valuetext'
    ).split(' '),
)

const PLACEHOLDER = /SYM_[0-9A-F]{8}/g
const WORD = /SYM_[0-9A-F]{8}|[\p{L}\p{M}\p{N}_]+/gu
const NAME_START = /[A-Za-z]/
const TAG_NAME = /[A-Za-z][A-Za-z0-9:_.-]*/y
const ATTR_NAME = /[^\s"'>/=<`]+/y
const SPACE = /\s*/y
const BARE_VALUE = /[^\s>]+/y
const RAW_TEXT = new Set(['script', 'style'])
// Elements whose own text names a control: readable only when it is a declared static label.
const LABEL_TAGS = new Set(['label', 'button', 'legend', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'th', 'caption', 'summary'])
// Attributes a selector is built from: masked word by word, only declared static words kept. A page
// can build an id or class from a record's data (`class="visit-outpatient"`), on a row or on a control.
const SELECTOR_ATTRS = new Set(['id', 'name', 'class', 'for'])
// Values HTML and ARIA enumerate (`type="email"`, `role="tab"`): UI words kept on any element.
const ENUM_ATTRS = new Set(['type', 'role'])
// Attributes that hold shown text: like LABEL_TAGS text.
const LABEL_ATTRS = new Set(['aria-label', 'placeholder'])
const VOID_TAGS = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'])
// After word masking, only these may remain of a label or selector; anything else (a check mark) means data.
const PLAIN_REST = /^[\x20-\x7e\s]*$/

class UnsupportedHtml extends Error {
    constructor(message: string) {
        super(`can't mask this page: ${message}`)
        this.name = 'UnsupportedHtml'
    }
}

function sticky(re: RegExp, text: string, at: number): string {
    re.lastIndex = at
    return re.exec(text)?.[0] ?? ''
}

export interface MaskOptions {
    /** Label texts from the caller's code that may stay readable where a page shows control names. */
    staticLabels?: readonly string[]
    /**
     * Words from the selectors in the caller's code (`email` from `#email`)
     * that may stay readable in an `id`, `name`, `class` or `for`, and in a
     * selector passed to `mask`. A word of `values` is replaced even so.
     */
    staticWords?: readonly string[]
}

const collapse = (text: string): string => text.replace(/\s+/g, ' ').trim()

export function maskHtmlForRepair(html: string, values: readonly string[] = [], options: MaskOptions = {}): MaskedPage {
    const key = randomBytes(32)
    const secret = new Set<string>()
    for (const v of values) for (const w of String(v).match(WORD) ?? []) secret.add(w.toLowerCase())
    const statics = new Set((options.staticLabels ?? []).map((l) => collapse(String(l))).filter(Boolean))
    const staticWords = new Set((options.staticWords ?? []).flatMap((w) => String(w).match(WORD) ?? []).map((w) => w.toLowerCase()))
    const toSym = new Map<string, string>()
    const toRaw = new Map<string, string>()

    const symbol = (word: string, whole = false): string => {
        if (/^SYM_[0-9A-F]{8}$/.test(word) && toRaw.has(word)) return word
        const low = word.toLowerCase()
        if (!whole && UI_VOCAB.has(low) && !secret.has(low)) return word
        const known = toSym.get(word)
        if (known) return known
        const sym = `SYM_${createHmac('sha256', key).update(word, 'utf8').digest('hex').slice(0, 8).toUpperCase()}`
        // Two words on one page with the same 32-bit tag would unmask wrong.
        if (toRaw.has(sym)) throw new Error('placeholder collision; refusing to mask this page')
        toSym.set(word, sym)
        toRaw.set(sym, word)
        return sym
    }
    // Longest first, so a value that contains another is replaced whole.
    const verbatim = [...new Set(values.map(String).filter((v) => v.trim()))].sort((a, b) => b.length - a.length)
    const maskValues = (text: string): string => {
        let out = text
        for (const v of verbatim) if (out.includes(v)) out = out.split(v).join(symbol(v, true))
        return out
    }
    const maskText = (text: string): string => maskValues(text).replace(WORD, (w) => symbol(w))
    /** Mask word by word, keeping UI words; whole when anything but plain ASCII would be left. */
    const maskLabel = (text: string): string => {
        const words = maskText(text)
        return PLAIN_REST.test(words.replace(PLACEHOLDER, '')) ? words : maskWhole(text)
    }
    /** One placeholder for the whole run, leading and trailing space kept. */
    const maskWhole = (text: string): string => {
        const m = /^(\s*)([\s\S]*?)(\s*)$/.exec(text) as RegExpExecArray
        return m[2] ? `${m[1]}${symbol(m[2], true)}${m[3]}` : text
    }
    /** Only declared static words stay; whole when anything but plain ASCII would be left. */
    const maskSelector = (text: string): string => {
        const words = maskValues(text).replace(WORD, (w) => {
            const low = w.toLowerCase()
            return staticWords.has(low) && !secret.has(low) ? w : symbol(w, true)
        })
        return PLAIN_REST.test(words.replace(PLACEHOLDER, '')) ? words : maskWhole(text)
    }
    const stack: string[] = []
    const tagName = (name: string): string => (HTML_TAGS.has(name.toLowerCase()) ? name : maskSelector(name))
    const attrName = (name: string): string => {
        const low = name.toLowerCase()
        if (HTML_ATTRS.has(low) || (low.startsWith('aria-') && ARIA_ATTRS.has(low.slice(5)))) return name
        const prefix = /^(aria|data)-/i.exec(name)?.[0] ?? ''
        return prefix + maskSelector(name.slice(prefix.length))
    }

    /** A declared static label stays as it is, unless a value's word is in it; anything else goes whole. */
    const maskShown = (text: string): string => {
        const folded = collapse(text)
        const ok =
            statics.has(folded) &&
            !(folded.match(WORD) ?? []).some((w) => secret.has(w.toLowerCase())) &&
            !verbatim.some((v) => text.includes(v))
        return ok ? text : maskWhole(text)
    }
    const maskBody = (text: string): string => (LABEL_TAGS.has(stack[stack.length - 1] ?? '') ? maskShown(text) : maskWhole(text))
    const maskAttr = (name: string, value: string): string => {
        const low = name.toLowerCase()
        if (ENUM_ATTRS.has(low)) return maskLabel(value)
        if (SELECTOR_ATTRS.has(low)) return maskSelector(value)
        return LABEL_ATTRS.has(low) ? maskShown(value) : maskWhole(value)
    }

    const src = String(html)
    const lower = src.toLowerCase()
    const n = src.length
    let out = ''
    let i = 0
    while (i < n) {
        const lt = src.indexOf('<', i)
        if (lt < 0) {
            out += maskBody(src.slice(i))
            break
        }
        out += maskBody(src.slice(i, lt))
        if (src.startsWith('<!--', lt)) {
            const end = src.indexOf('-->', lt + 4)
            if (end < 0) throw new UnsupportedHtml('unclosed comment')
            i = end + 3
            continue
        }
        const next = src[lt + 1] ?? ''
        if (next === '!') {
            const doctype = /^<!doctype\s+html\s*>/i.exec(src.slice(lt, lt + 64))
            if (!doctype) throw new UnsupportedHtml('a <! declaration other than <!doctype html>')
            out += '<!doctype html>'
            i = lt + doctype[0].length
            continue
        }
        if (next === '?') throw new UnsupportedHtml('a processing instruction')
        const closing = next === '/'
        let j = lt + (closing ? 2 : 1)
        if (!NAME_START.test(src[j] ?? '')) {
            // A "<" that starts no tag is text.
            out += '<'
            i = lt + 1
            continue
        }
        const name = sticky(TAG_NAME, src, j)
        j += name.length
        let tag = `<${closing ? '/' : ''}${tagName(name)}`
        for (;;) {
            const ws = sticky(SPACE, src, j)
            j += ws.length
            if (j >= n) throw new UnsupportedHtml(`unclosed <${name}> tag`)
            const c = src[j]
            if (c === '>') {
                tag += `${ws}>`
                j += 1
                break
            }
            if (c === '/' && src[j + 1] === '>') {
                tag += `${ws}/>`
                j += 2
                break
            }
            if (c === '/') {
                j += 1
                continue
            }
            const attr = sticky(ATTR_NAME, src, j)
            if (!attr) throw new UnsupportedHtml(`unexpected ${JSON.stringify(c)} in <${name}>`)
            j += attr.length
            tag += ws + attrName(attr)
            const before = sticky(SPACE, src, j)
            if (src[j + before.length] !== '=') continue
            j += before.length + 1
            const after = sticky(SPACE, src, j)
            j += after.length
            const q = src[j]
            let value: string
            let quote = ''
            if (q === '"' || q === "'") {
                const close = src.indexOf(q, j + 1)
                if (close < 0) throw new UnsupportedHtml(`unclosed quote in <${name}>`)
                value = src.slice(j + 1, close)
                quote = q
                j = close + 1
            } else {
                value = sticky(BARE_VALUE, src, j)
                if (!value || /["'<=`]/.test(value)) throw new UnsupportedHtml(`a bad unquoted value in <${name}>`)
                j += value.length
            }
            tag += `${before}=${after}${quote}${maskAttr(attr, value)}${quote}`
        }
        const low = name.toLowerCase()
        if (!closing && RAW_TEXT.has(low) && !tag.endsWith('/>')) {
            // Drop the element and its body.
            const endTag = lower.indexOf(`</${low}`, j)
            const gt = endTag < 0 ? -1 : src.indexOf('>', endTag)
            if (gt < 0) throw new UnsupportedHtml(`unclosed <${low}>`)
            i = gt + 1
            continue
        }
        if (RAW_TEXT.has(low)) {
            i = j
            continue
        }
        if (closing) {
            const at = stack.lastIndexOf(low)
            if (at >= 0) stack.length = at
        } else if (!VOID_TAGS.has(low) && !tag.endsWith('/>')) stack.push(low)
        out += tag
        i = j
    }

    return {
        html: out,
        mask: maskSelector,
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
    /**
     * For a fill: the parameter the value comes from, as `param_<n>` unless
     * `repairParamNames` lists its name. Never the value.
     */
    param: string | null
    /** A fixed code, never the driver's message: `selector_not_found` (a Playwright timeout) or `step_failed`. */
    error: string
    /** The page now, masked by `maskHtmlForRepair`. */
    maskedHtml: string
}
