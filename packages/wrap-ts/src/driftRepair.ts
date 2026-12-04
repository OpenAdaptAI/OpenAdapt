import { createHmac, randomBytes } from 'node:crypto'

/**
 * A masked copy of a page for a repair agent that must never see field values.
 *
 * `maskHtmlForRepair(html, values, { staticLabels, staticSelectors })` keeps
 * the page's structure and replaces what the page holds with placeholders
 * like `SYM_1A2B3C4D`. A page can build an id or class from a record's data
 * (`class="visit-outpatient"` on another record's row or on a control
 * rendered for it), so in `id`, `name` and `for` the whole value stays
 * readable only when one of `staticSelectors` (the selectors in the caller's
 * code) names it for that attribute, and on the tag it names, if any
 * (`button.filter-open` keeps `filter-open` in a button's class, not in a
 * row's); a label's `for` may name a declared id. In `class`, each class stays
 * only when declared the same way. Everything else there is replaced, one
 * placeholder per value or class: a declared word inside another value
 * (`visit-open` next to a declared `.open`) is not kept. `type` stays only
 * when it is a whole input type on an `<input>` or a button type on a
 * `<button>` (a link's `type` is a MIME type a page can build from data), and
 * `role` only when each of its words is an ARIA role. Text a page
 * shows can be data even where it names a control (a row header or a
 * heading that holds another record's visit type), so the text of a label,
 * button, legend, heading or table header, and `aria-label` and
 * `placeholder`, stays readable only when it is exactly one of
 * `staticLabels` (label texts from the caller's code) and holds no word of
 * `values`; otherwise it is replaced whole, by one placeholder. Everything
 * else that can carry data is replaced whole too: every other attribute
 * value (`value`, `title`, `data-*`, ...) and every text run in any other
 * element (a list item, a table cell, another record's row), so no word or
 * symbol of it survives. A value, class or label that holds a value from
 * `values` or a word of one is always replaced, even when declared. Script and
 * style elements and comments are dropped.
 *
 * Each tag is parsed (quotes and all) and written again from its parts.
 * Standard HTML tag, attribute and ARIA attribute names are kept, and so is
 * a tag a declared selector names; any other name (a custom element,
 * `data-patient-17`) is replaced whole after its `data-` or `aria-` prefix,
 * so an identifier in a name doesn't leak either. Input the parser doesn't handle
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
    /** Mask a selector with the same placeholders: a declared selector stays whole; otherwise only declared values and standard names stay. */
    mask(text: string): string
}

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
// `type` and `role`: kept only when the whole value is one HTML or ARIA defines for that element. A
// `type` elsewhere (`<a type="text/outpatient">`) is a MIME type a page can build from data.
const INPUT_TYPES = new Set(
    (
        'text password email tel url number search date time datetime-local month week color range ' +
        'checkbox radio file submit reset button image hidden'
    ).split(' '),
)
const BUTTON_TYPES = new Set(['submit', 'reset', 'button'])
const ARIA_ROLES = new Set(
    (
        'alert alertdialog application article banner blockquote button caption cell checkbox code ' +
        'columnheader combobox complementary contentinfo definition deletion dialog directory document ' +
        'emphasis feed figure form generic grid gridcell group heading img insertion link list listbox ' +
        'listitem log main mark marquee math menu menubar menuitem menuitemcheckbox menuitemradio meter ' +
        'navigation none note option paragraph presentation progressbar radio radiogroup region row ' +
        'rowgroup rowheader scrollbar search searchbox separator slider spinbutton status strong subscript ' +
        'superscript switch tab table tablist tabpanel term textbox time timer toolbar tooltip tree treegrid treeitem'
    ).split(' '),
)
// Attributes that hold shown text: like LABEL_TAGS text.
const LABEL_ATTRS = new Set(['aria-label', 'placeholder'])
const VOID_TAGS = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'])
const IDENT = /-?[A-Za-z_\u00a0-\uffff][\w\u00a0-\uffff-]*/y
const ATTR_SELECTOR = /^\s*([\w:-]+)\s*(?:([~|^$*]?)=\s*(?:"([^"]*)"|'([^']*)'|([^\s\]]+))\s*[is]?)?\s*$/
// The parts of a selector `mask` looks at: a quoted string, or a run of anything but CSS syntax.
const SELECTOR_PART = /(["'])([^"']*)\1|[^\s#.[\]=~|^$*:()>+,"']+/g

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
     * Selectors from the caller's code (`#email`, `button.filter-open`).
     * Their ids, classes and `name`/`for` values stay readable, each only as
     * a whole value of the attribute it is declared for, and on the tag it is
     * declared with when it names one; and in a selector passed to `mask`. A
     * value that holds a word of `values` is replaced even so.
     */
    staticSelectors?: readonly string[]
}

const collapse = (text: string): string => text.replace(/\s+/g, ' ').trim()
const HTML_ASCII_SPACE = /[ \t\n\f\r]+/
const HTML_ASCII_CLASS_TOKEN = /[^ \t\n\f\r]+/g

interface CompoundRule {
    tag: string | null
    attrs: [string, string, 'exact' | 'token'][]
}

/**
 * Split a selector list on top-level commas (outside `[...]`, `(...)`, quotes).
 */
function splitSelectorList(raw: string): string[] {
    const out: string[] = []
    let start = 0
    let bracket = 0
    let paren = 0
    let quote = ''
    for (let i = 0; i < raw.length; i++) {
        const c = raw[i] as string
        if (quote) {
            if (c === '\\') i += 1
            else if (c === quote) quote = ''
            continue
        }
        if (c === '"' || c === "'") quote = c
        else if (c === '[') bracket += 1
        else if (c === ']' && bracket > 0) bracket -= 1
        else if (c === '(') paren += 1
        else if (c === ')' && paren > 0) paren -= 1
        else if (c === ',' && bracket === 0 && paren === 0) {
            out.push(raw.slice(start, i))
            start = i + 1
        }
    }
    out.push(raw.slice(start))
    return out
}

/**
 * Parse only single-element compound selectors (no ancestor/sibling
 * combinators, pseudo-classes, wildcards, or unchecked attribute predicates).
 * A selector with container context (such as `.toolbar button.outpatient`) is
 * skipped rather than flattening `.outpatient` onto unrelated buttons.
 */
function parseDeclaredRules(selectors: readonly string[]): {
    rules: CompoundRule[]
    idOnlyIds: Set<string>
    values: Set<string>
    tags: Set<string>
} {
    const rules: CompoundRule[] = []
    const idOnlyIds = new Set<string>()
    const values = new Set<string>()
    const tags = new Set<string>()
    for (const raw of selectors) {
        for (const piece of splitSelectorList(String(raw))) {
            const sel = piece.trim()
            if (!sel) continue
            let tag: string | null = null
            const attrs: [string, string, 'exact' | 'token'][] = []
            let ok = true
            let i = 0
            while (i < sel.length) {
                const c = sel[i] as string
                if (/[\s>+~:*]/.test(c)) {
                    ok = false
                    break
                }
                if (c === '#' || c === '.') {
                    const ident = sticky(IDENT, sel, i + 1)
                    if (!ident) {
                        ok = false
                        break
                    }
                    attrs.push(c === '#' ? ['id', ident, 'exact'] : ['class', ident, 'token'])
                    i += 1 + ident.length
                } else if (c === '[') {
                    const end = sel.indexOf(']', i)
                    if (end < 0) {
                        ok = false
                        break
                    }
                    const m = ATTR_SELECTOR.exec(sel.slice(i + 1, end))
                    const attr = m?.[1]?.toLowerCase() ?? ''
                    const value = m?.[3] ?? m?.[4] ?? m?.[5]
                    if (!m || value === undefined || !SELECTOR_ATTRS.has(attr) || (m[2] !== '' && !(m[2] === '~' && attr === 'class'))) {
                        ok = false
                        break
                    }
                    if (attr === 'class' && m[2] === '~') {
                        // CSS [class~="..."] matches nothing when the operand is empty or contains ASCII whitespace.
                        if (!value || HTML_ASCII_SPACE.test(value)) {
                            ok = false
                            break
                        }
                        attrs.push(['class', value, 'token'])
                    } else if (attr === 'class') {
                        if (!value.trim()) {
                            ok = false
                            break
                        }
                        attrs.push(['class', value, 'exact'])
                    } else {
                        attrs.push([attr, value, 'exact'])
                    }
                    i = end + 1
                } else {
                    if (i !== 0) {
                        ok = false
                        break
                    }
                    const ident = sticky(IDENT, sel, i)
                    if (!ident) {
                        ok = false
                        break
                    }
                    tag = ident.toLowerCase()
                    i += ident.length
                }
            }
            if (!ok || !attrs.length) continue
            rules.push({ tag, attrs })
            if (tag) tags.add(tag)
            for (const [, v] of attrs) values.add(v)
            if (attrs.length === 1 && attrs[0]?.[0] === 'id') idOnlyIds.add(attrs[0][1])
        }
    }
    return { rules, idOnlyIds, values, tags }
}

export function maskHtmlForRepair(html: string, values: readonly string[] = [], options: MaskOptions = {}): MaskedPage {
    const key = randomBytes(32)
    const secret = new Set<string>()
    for (const v of values) for (const w of String(v).match(WORD) ?? []) secret.add(w.toLowerCase())
    const statics = new Set((options.staticLabels ?? []).map((l) => collapse(String(l))).filter(Boolean))
    const declaredSelectors = new Set((options.staticSelectors ?? []).map(String))
    const declared = parseDeclaredRules([...declaredSelectors])
    const toSym = new Map<string, string>()
    const toRaw = new Map<string, string>()

    const symbol = (word: string): string => {
        if (/^SYM_[0-9A-F]{8}$/.test(word) && toRaw.has(word)) return word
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
    /** True when `text` holds a value or a word of one. */
    const leaks = (text: string): boolean =>
        verbatim.some((v) => text.includes(v)) || (text.match(WORD) ?? []).some((w) => secret.has(w.toLowerCase()))
    /** One placeholder for the whole run, leading and trailing space kept. */
    const maskWhole = (text: string): string => {
        const m = /^(\s*)([\s\S]*?)(\s*)$/.exec(text) as RegExpExecArray
        return m[2] ? `${m[1]}${symbol(m[2])}${m[3]}` : text
    }
    /** Attribute values permitted to stay readable on one specific element. */
    const allowedOnElement = (
        tagLow: string,
        attrs: ReadonlyMap<string, string>,
        classes: ReadonlySet<string>,
    ): Set<string> => {
        const ok = new Set<string>()
        for (const rule of declared.rules) {
            if (rule.tag !== null && rule.tag !== tagLow) continue
            const matches = rule.attrs.every(([attr, val, op]) => {
                if (attr === 'class' && op === 'token') return classes.has(val)
                if (attr === 'class' && op === 'exact') return attrs.get('class') === val
                return (attrs.get(attr)?.trim() ?? '') === val
            })
            if (!matches) continue
            for (const [attr, val, op] of rule.attrs) {
                if (!leaks(val)) {
                    ok.add(attr === 'class' && op === 'exact' ? `class-exact\u0000${val}` : `${attr}\u0000${val}`)
                }
            }
        }
        return ok
    }
    /**
     * `id`, `name`, `for`: kept only when a declared single-element selector
     * matches this exact element (a label's `for` may name an id-only rule).
     * `class`: exact `[class="..."]` keeps the full attribute only on exact
     * match; `.cls` / `[class~="cls"]` keeps only matched tokens.
     */
    const maskSelectorAttr = (attr: string, value: string, allowed: ReadonlySet<string>): string => {
        if (attr === 'class') {
            if (allowed.has(`class-exact\u0000${value}`)) return value
            return value.replace(HTML_ASCII_CLASS_TOKEN, (c) => (allowed.has(`class\u0000${c}`) ? c : symbol(c)))
        }
        const whole = value.trim()
        const ok =
            allowed.has(`${attr}\u0000${whole}`) ||
            (attr === 'for' && !leaks(whole) && declared.idOnlyIds.has(whole))
        return ok ? value : maskWhole(value)
    }
    /** `type` and `role` stay only when the whole value is one HTML or ARIA defines for this element. */
    const maskEnum = (attr: string, value: string, tag: string): string => {
        const v = value.trim().toLowerCase()
        let ok = false
        if (attr === 'type') ok = (tag === 'input' && INPUT_TYPES.has(v)) || (tag === 'button' && BUTTON_TYPES.has(v))
        else {
            const roles = v.split(/\s+/).filter(Boolean)
            ok = roles.length > 0 && roles.every((r) => ARIA_ROLES.has(r))
        }
        return ok && !leaks(value) ? value : maskWhole(value)
    }
    /** A selector: kept whole when declared; otherwise only declared values and standard names stay. */
    const maskSelector = (text: string): string => {
        if (declaredSelectors.has(text) && !leaks(text)) return text
        return text.replace(SELECTOR_PART, (m: string, q: string | undefined, inner: string | undefined) => {
            const part = q ? (inner as string) : m
            const low = part.toLowerCase()
            const keep = !leaks(part) && (declared.values.has(part) || declared.tags.has(low) || HTML_TAGS.has(low) || HTML_ATTRS.has(low))
            const out = keep || !part ? part : symbol(part)
            return q ? `${q}${out}${q}` : out
        })
    }
    const stack: string[] = []
    const tagName = (name: string): string => {
        const low = name.toLowerCase()
        return (HTML_TAGS.has(low) || declared.tags.has(low)) && !leaks(name) ? name : symbol(name)
    }
    const attrName = (name: string): string => {
        const low = name.toLowerCase()
        if (HTML_ATTRS.has(low) || (low.startsWith('aria-') && ARIA_ATTRS.has(low.slice(5)))) return name
        const prefix = /^(aria|data)-/i.exec(name)?.[0] ?? ''
        return prefix + symbol(name.slice(prefix.length))
    }

    /** A declared static label stays as it is, unless a value's word is in it; anything else goes whole. */
    const maskShown = (text: string): string => (statics.has(collapse(text)) && !leaks(text) ? text : maskWhole(text))
    const maskBody = (text: string): string => (LABEL_TAGS.has(stack[stack.length - 1] ?? '') ? maskShown(text) : maskWhole(text))
    const maskAttr = (name: string, value: string, tag: string, allowed: ReadonlySet<string>): string => {
        const low = name.toLowerCase()
        if (low === 'type' || low === 'role') return maskEnum(low, value, tag)
        if (SELECTOR_ATTRS.has(low)) return maskSelectorAttr(low, value, allowed)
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
        const low = name.toLowerCase()
        const parsedAttrs: { ws: string; attr: string; hasVal: boolean; before: string; after: string; quote: string; value: string }[] = []
        let endMarker = ''
        for (;;) {
            const ws = sticky(SPACE, src, j)
            j += ws.length
            if (j >= n) throw new UnsupportedHtml(`unclosed <${name}> tag`)
            const c = src[j]
            if (c === '>') {
                endMarker = `${ws}>`
                j += 1
                break
            }
            if (c === '/' && src[j + 1] === '>') {
                endMarker = `${ws}/>`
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
            const before = sticky(SPACE, src, j)
            if (src[j + before.length] !== '=') {
                parsedAttrs.push({ ws, attr, hasVal: false, before: '', after: '', quote: '', value: '' })
                continue
            }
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
            parsedAttrs.push({ ws, attr, hasVal: true, before, after, quote, value })
        }
        const elemAttrs = new Map<string, string>()
        const elemClasses = new Set<string>()
        if (!closing) {
            for (const p of parsedAttrs) {
                if (!p.hasVal) continue
                const aLow = p.attr.toLowerCase()
                if (aLow === 'class') {
                    if (!elemAttrs.has('class')) elemAttrs.set('class', p.value)
                    for (const tok of p.value.split(HTML_ASCII_SPACE).filter(Boolean)) elemClasses.add(tok)
                } else if (SELECTOR_ATTRS.has(aLow) && !elemAttrs.has(aLow)) {
                    elemAttrs.set(aLow, p.value)
                }
            }
        }
        const allowed = closing ? new Set<string>() : allowedOnElement(low, elemAttrs, elemClasses)
        let tag = `<${closing ? '/' : ''}${tagName(name)}`
        for (const p of parsedAttrs) {
            tag += p.ws + attrName(p.attr)
            if (p.hasVal) {
                tag += `${p.before}=${p.after}${p.quote}${maskAttr(p.attr, p.value, low, allowed)}${p.quote}`
            }
        }
        tag += endMarker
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
