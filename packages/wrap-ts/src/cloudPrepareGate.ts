import { randomUUID } from 'node:crypto'

import type { StagedCard } from './autoCompile.js'
import { normalizeText } from './canonical.js'

const VAR_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/
// Generated bindings are `$param_<n>`. A declared name of that shape is sent as its own slot, so two
// bindings never share a name.
const GENERATED = /^param_\d+$/i
const NOT_SENT = '(not sent)'
const WORD = /[\p{L}\p{M}\p{N}]+/gu

/** The sign-off card `cloudPrepareGate` sends. It holds no typed value. */
export interface PrepareCard {
    card_id: string
    portal_origin: string
    staged_bindings: Record<string, string>
    unresolved_slots: string[]
    control_labels: Record<string, string>
    control_selectors: Record<string, string>
    created_at_utc: string
    workflow_summary: string
    commit_mode: 'DRAFT_TO_COMMIT'
    redacted_preview: true
}

/** Names and an origin from your code, the only descriptive text the card may carry besides labels. */
export interface PrepareCardConfig {
    /** Labels for selectors (`{'#email': 'Email'}`). Fields without one go as `field_<n>`. */
    labels?: Record<string, string>
    /**
     * Parameter names that may be sent as they are (`['email', 'name']`).
     * Every other parameter goes as `$param_<n>`: a runtime parameter name can
     * itself be a record code. `param_<n>` is kept for generated slots, so a
     * listed name of that shape goes as its own slot too.
     */
    paramNames?: readonly string[]
    /** The portal's origin (`https://crm.example.com`). Default `app`: the first page's URL can name a record. */
    portalOrigin?: string
}

/**
 * The sign-off card for `card` with no typed value in it, in the shape
 * Python's `openadapt.auto_compile.zero_phi_prepare_card` builds.
 *
 * Nothing on the card is copied from the page, the agent's trace or the
 * run's parameters. A selector can name a record (`tr[data-row="r-77"]`) in
 * a way no value check can see, so each field is sent as a generated slot
 * (`field_1`, `field_2`, ...), or as the label `config.labels` gives for its
 * selector. Each field is bound to the parameter the compiler bound it to
 * (`card.bindings`: `fieldParams`, or the one parameter with its value; an
 * emptied field bound through `fieldParams` included) as a generated slot
 * (`$param_<n>`, n counting the sorted parameter names), or as `$name` when
 * `config.paramNames` lists the name and it isn't of the reserved form
 * `param_<n>`, or to `(not sent)` when the compiler bound it to none. The
 * binding is never guessed again from the values, so two fields whose
 * parameters held the same value keep their own slots. The origin is `config.portalOrigin` reduced to
 * scheme and host, else `app`. Labels, names and the origin come from the
 * caller's code; one that contains a value the run holds, or shares a word
 * with one, is still replaced by its slot. The summary names only the
 * workflow and the field count, checked the same way. The card id is random.
 * A reviewer sees how many fields will be saved and from which parameters;
 * the values stay on this computer.
 */
export function zeroPhiPrepareCard(card: StagedCard, cardId?: string, config: PrepareCardConfig = {}): PrepareCard {
    const labels = config.labels ?? {}
    const trustedNames = new Set(config.paramNames ?? [])
    const raw = [
        ...Object.values(card.params).map(String),
        ...Object.values(card.fields),
        ...card.steps.map((s) => s.value ?? ''),
    ]
    const values = raw.map((v) => normalizeText(v)).filter(Boolean)
    const valueWords = new Set(values.flatMap((v) => v.match(WORD) ?? []))
    const leaks = (text: string): boolean => {
        const folded = normalizeText(text)
        if (values.some((v) => folded.includes(v))) return true
        return (folded.match(WORD) ?? []).some((w) => valueWords.has(w))
    }
    const paramNames = Object.keys(card.params).sort()
    const bindings: Record<string, string> = {}
    const outLabels: Record<string, string> = {}
    const selectors: Record<string, string> = {}
    const bound = card.bindings ?? {}
    Object.keys(card.fields).forEach((target, index) => {
        const param = Object.hasOwn(bound, target) ? bound[target] : null
        let binding = NOT_SENT
        if (typeof param === 'string' && Object.hasOwn(card.params, param)) {
            const named = trustedNames.has(param) && VAR_NAME.test(param) && !GENERATED.test(param) && !leaks(param)
            binding = named ? `$${param}` : `$param_${paramNames.indexOf(param) + 1}`
        }
        bindings[String(index)] = binding
        const slot = `field_${index + 1}`
        const label = labels[target]
        outLabels[String(index)] = label !== undefined && label.trim() && !leaks(label) ? label : slot
        selectors[String(index)] = slot
    })
    let origin = ''
    if (config.portalOrigin) {
        try {
            const url = new URL(config.portalOrigin)
            if (url.protocol && url.host) origin = `${url.protocol}//${url.host}`
        } catch {
            // Not an absolute URL.
        }
    }
    if (!origin || leaks(origin)) origin = 'app'
    const workflow = leaks(card.workflowId) ? 'workflow' : card.workflowId
    return {
        card_id: cardId ?? `ac_${randomUUID().replaceAll('-', '')}`,
        portal_origin: origin,
        staged_bindings: bindings,
        unresolved_slots: [],
        control_labels: outLabels,
        control_selectors: selectors,
        created_at_utc: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'),
        workflow_summary: `${workflow}: ${Object.keys(card.fields).length} field(s) staged`,
        commit_mode: 'DRAFT_TO_COMMIT',
        redacted_preview: true,
    }
}

const isRecord = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v)

function exactStringMapEqual(actual: unknown, expected: Record<string, string>): boolean {
    if (!isRecord(actual)) return false
    const expectedKeys = Object.keys(expected)
    const actualKeys = Object.keys(actual)
    if (actualKeys.length !== expectedKeys.length) return false
    return expectedKeys.every((k) => Object.hasOwn(actual, k) && typeof actual[k] === 'string' && actual[k] === expected[k])
}

/**
 * Why an approval doesn't approve exactly `card`, or null when it does. The
 * save that follows types the staged values, so anything the reviewer saw
 * differently or changed on the card would be approved and never sent.
 */
function approvalChanges(answer: Record<string, unknown>, card: PrepareCard): string | null {
    const serverCard = answer.card
    if (!isRecord(serverCard)) return 'the approval carries no card to compare with the staged card'
    if (serverCard.card_id !== card.card_id) return 'the returned card_id does not match the staged card'
    if (serverCard.portal_origin !== card.portal_origin) return 'the returned portal_origin does not match the staged card'
    if (serverCard.workflow_summary !== card.workflow_summary) return 'the returned workflow_summary does not match the staged card'
    if (serverCard.commit_mode !== card.commit_mode) return 'the returned commit_mode does not match the staged card'
    if (serverCard.redacted_preview !== card.redacted_preview) return 'the returned redacted_preview does not match the staged card'
    if (!Array.isArray(serverCard.unresolved_slots) || serverCard.unresolved_slots.length !== 0) {
        return 'the returned card has unresolved slots'
    }
    if (!exactStringMapEqual(serverCard.staged_bindings, card.staged_bindings)) {
        return 'the card the server holds does not match the staged bindings'
    }
    if (!exactStringMapEqual(serverCard.control_labels, card.control_labels)) {
        return 'the card the server holds does not match the staged control labels'
    }
    if (!exactStringMapEqual(serverCard.control_selectors, card.control_selectors)) {
        return 'the card the server holds does not match the staged control selectors'
    }

    const signed = answer.resolution
    if (!isRecord(signed)) return 'the approval carries no resolution to verify'
    if (signed.card_id !== card.card_id) return 'the approval resolution is for another card'
    if (signed.action !== 'approve') return 'the approval resolution action is not approve'
    if (signed.portal_origin !== card.portal_origin) return 'the approval resolution portal_origin does not match the staged card'
    if (signed.commit_mode !== undefined && signed.commit_mode !== card.commit_mode) {
        return 'the approval resolution commit_mode does not match the staged card'
    }
    if (typeof signed.prose_text === 'string' && signed.prose_text.trim()) {
        return 'the approval supplies text the staged save does not hold'
    }
    if (!isRecord(signed.merged_bindings)) return 'the approval carries no bindings to compare with the staged card'
    const merged = signed.merged_bindings
    const staged = card.staged_bindings
    const keys = new Set([...Object.keys(merged), ...Object.keys(staged)])
    for (const k of keys) {
        if (!Object.hasOwn(staged, k)) return `the approval binds field ${k}, which was not staged`
        if (!Object.hasOwn(merged, k)) return `the approval leaves out field ${k}`
        if (typeof merged[k] !== 'string' || merged[k] !== staged[k]) {
            return `the approval binds field ${k} to another parameter than the staged card`
        }
    }
    const choice = signed.resolution
    if (isRecord(choice)) {
        if (choice.card_id !== undefined && choice.card_id !== card.card_id) {
            return 'the nested approval resolution is for another card'
        }
        if (isRecord(choice.parameter_values) && Object.keys(choice.parameter_values).length) {
            return 'the approval supplies parameter values the staged save does not hold'
        }
        if (typeof choice.prose_text === 'string' && choice.prose_text.trim()) {
            return 'the approval supplies text the staged save does not hold'
        }
    }
    return null
}

export interface CloudPrepareGateOptions {
    apiKey?: string | null
    /** How long to wait for a person while the card is pending. Default 10 minutes. */
    timeoutMs?: number
    pollMs?: number
    /** Per-request timeout. */
    requestTimeoutMs?: number
    fetch?: typeof fetch
    sleep?: (ms: number) => Promise<void>
    now?: () => number
    /** Labels for selectors, written in your code (`{'#email': 'Email'}`). Fields without one go as `field_<n>`. */
    labels?: Record<string, string>
    /** Parameter names, written in your code, that may be sent as they are. Others go as `$param_<n>`. */
    paramNames?: readonly string[]
    /** The portal's origin, written in your code. Default `app`. */
    portalOrigin?: string
}

/** The callable `cloudPrepareGate` returns, with the last card id and status for logs. */
export interface CloudPrepareGate {
    (card: StagedCard): Promise<boolean>
    lastCardId: string | null
    lastStatus: string
}

/**
 * An `onBeforeCommit` that waits for a person to sign off the save.
 *
 * It posts `{"type": "enqueue", "card": zeroPhiPrepareCard(card)}` to
 * `<baseUrl>/api/prepare` (`Authorization: Bearer <apiKey>`), then polls
 * `GET <baseUrl>/api/prepare?card_id=<id>` every `pollMs`. It returns true
 * only when the status is `approved`, arrives before `timeoutMs` has
 * passed since the enqueue started, and approves exactly the staged card:
 * the answer's `resolution.merged_bindings` must equal the card's
 * `staged_bindings`, and the resolution may add no parameter values or text.
 * The browser holds the staged values, so a reviewer's corrected binding
 * would be approved on the card and never typed; that approval returns
 * false. `rejected`, `not_found`, an answer for a different card, an
 * approval with no bindings to compare, any HTTP or network error, and a
 * late answer all return false too, and then nothing is saved.
 */
export function cloudPrepareGate(baseUrl: string, options: CloudPrepareGateOptions = {}): CloudPrepareGate {
    const url = `${baseUrl.replace(/\/+$/, '')}/api/prepare`
    const apiKey = options.apiKey || null
    const timeoutMs = options.timeoutMs ?? 600_000
    const pollMs = options.pollMs ?? 2_000
    const requestTimeoutMs = options.requestTimeoutMs ?? 10_000
    const fetchImpl = options.fetch ?? fetch
    const sleep = options.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)))
    const now = options.now ?? Date.now

    const call = async (target: string, body?: unknown, waitMs = requestTimeoutMs): Promise<unknown> => {
        const headers: Record<string, string> = { Accept: 'application/json' }
        if (body !== undefined) headers['Content-Type'] = 'application/json'
        if (apiKey) headers.Authorization = `Bearer ${apiKey}`
        const resp = await fetchImpl(target, {
            method: body !== undefined ? 'POST' : 'GET',
            headers,
            body: body !== undefined ? JSON.stringify(body) : undefined,
            signal: AbortSignal.timeout(waitMs),
        })
        const text = await resp.text()
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
        return text ? JSON.parse(text) : null
    }

    const gate = (async (card: StagedCard): Promise<boolean> => {
        // The card can be pending on the server as soon as the POST arrives, so the
        // deadline starts before it and both requests share the one budget.
        const deadline = now() + Math.max(0, timeoutMs)
        const late = () => {
            gate.lastStatus = 'timed out while pending'
            return false
        }
        const left = () => Math.min(requestTimeoutMs, Math.max(1, deadline - now()))
        const payload = zeroPhiPrepareCard(card, undefined, {
            labels: options.labels,
            paramNames: options.paramNames,
            portalOrigin: options.portalOrigin,
        })
        const cardId = payload.card_id
        gate.lastCardId = cardId
        let sent: unknown
        try {
            sent = await call(url, { type: 'enqueue', card: payload }, left())
        } catch (err) {
            gate.lastStatus = `not queued: ${(err as Error).message}`
            return false
        }
        if (!sent || typeof sent !== 'object' || (sent as { accepted?: unknown }).accepted !== true) {
            gate.lastStatus = `not queued: ${JSON.stringify(sent)}`
            return false
        }
        const query = `${url}?${new URLSearchParams({ card_id: cardId })}`
        for (;;) {
            // An approval that arrives after the deadline doesn't count: check before asking and after the answer.
            if (now() >= deadline) return late()
            let answer: unknown
            try {
                answer = await call(query, undefined, left())
            } catch (err) {
                gate.lastStatus = `status unreadable: ${(err as Error).message}`
                return false
            }
            if (!answer || typeof answer !== 'object' || (answer as { card_id?: unknown }).card_id !== cardId) {
                gate.lastStatus = `status for another card: ${JSON.stringify(answer)}`
                return false
            }
            const status = (answer as { status?: unknown }).status
            if (now() >= deadline) return late()
            gate.lastStatus = String(status)
            if (status === 'approved') {
                const changed = approvalChanges(answer as Record<string, unknown>, payload)
                if (changed === null) return true
                gate.lastStatus = `approved with changes, not saved: ${changed}`
                return false
            }
            if (status !== 'pending') return false
            await sleep(Math.min(pollMs, Math.max(0, deadline - now())))
        }
    }) as CloudPrepareGate
    gate.lastCardId = null
    gate.lastStatus = 'not sent'
    return gate
}
