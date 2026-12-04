import { randomUUID } from 'node:crypto'

import type { StagedCard } from './autoCompile.js'
import { normalizeText } from './canonical.js'

const VAR_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/
const NOT_SENT = '(not sent)'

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

/**
 * The sign-off card for `card` with no typed value in it, the same card
 * Python's `openadapt.auto_compile.zero_phi_prepare_card` builds.
 *
 * Each filled field is bound to the parameter it came from (`$name`), or to
 * `(not sent)` when its value matches no single parameter. Any other text
 * that contains a parameter value (a selector, the app name, the workflow id)
 * is replaced by `(not sent)` too. The card id is random, so it says nothing
 * about the record. A reviewer sees which fields will be saved from which
 * parameters; the values stay on this computer.
 */
export function zeroPhiPrepareCard(card: StagedCard, cardId?: string): PrepareCard {
    const values = Object.values(card.params)
        .map((v) => normalizeText(String(v)))
        .filter(Boolean)
    const scrub = (text: string): string => {
        const folded = normalizeText(text)
        return values.some((v) => folded.includes(v)) ? NOT_SENT : text
    }
    const bindings: Record<string, string> = {}
    const labels: Record<string, string> = {}
    const selectors: Record<string, string> = {}
    Object.entries(card.fields).forEach(([target, value], index) => {
        const sources = Object.keys(card.params).filter((k) => String(card.params[k]) === value)
        const only = sources[0]
        bindings[String(index)] =
            sources.length === 1 && only !== undefined && normalizeText(value) && VAR_NAME.test(only) ? `$${only}` : NOT_SENT
        labels[String(index)] = scrub(target)
        selectors[String(index)] = scrub(target)
    })
    let origin = ''
    const firstGoto = card.steps.find((s) => s.op === 'goto')
    if (firstGoto) {
        try {
            const url = new URL(firstGoto.target)
            if (url.protocol && url.host) origin = `${url.protocol}//${url.host}`
        } catch {
            // Not an absolute URL.
        }
    }
    origin = scrub(origin || `app:${card.app}`)
    const summary = scrub(
        `${card.workflowId}: ${Object.keys(card.fields).length} field(s) staged, saved by ${card.commitTarget}`,
    )
    return {
        card_id: cardId ?? `ac_${randomUUID().replaceAll('-', '')}`,
        portal_origin: origin !== NOT_SENT ? origin : 'app',
        staged_bindings: bindings,
        unresolved_slots: [],
        control_labels: labels,
        control_selectors: selectors,
        created_at_utc: new Date().toISOString().replace(/\.\d{3}Z$/, 'Z'),
        workflow_summary: summary,
        commit_mode: 'DRAFT_TO_COMMIT',
        redacted_preview: true,
    }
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
 * only when the status is `approved`. `rejected`, `not_found`, an answer for
 * a different card, any HTTP or network error, and `timeoutMs` passing while
 * `pending` all return false, and then nothing is saved.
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

    const call = async (target: string, body?: unknown): Promise<unknown> => {
        const headers: Record<string, string> = { Accept: 'application/json' }
        if (body !== undefined) headers['Content-Type'] = 'application/json'
        if (apiKey) headers.Authorization = `Bearer ${apiKey}`
        const resp = await fetchImpl(target, {
            method: body !== undefined ? 'POST' : 'GET',
            headers,
            body: body !== undefined ? JSON.stringify(body) : undefined,
            signal: AbortSignal.timeout(requestTimeoutMs),
        })
        const text = await resp.text()
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
        return text ? JSON.parse(text) : null
    }

    const gate = (async (card: StagedCard): Promise<boolean> => {
        const payload = zeroPhiPrepareCard(card)
        const cardId = payload.card_id
        gate.lastCardId = cardId
        let sent: unknown
        try {
            sent = await call(url, { type: 'enqueue', card: payload })
        } catch (err) {
            gate.lastStatus = `not queued: ${(err as Error).message}`
            return false
        }
        if (!sent || typeof sent !== 'object' || (sent as { accepted?: unknown }).accepted !== true) {
            gate.lastStatus = `not queued: ${JSON.stringify(sent)}`
            return false
        }
        const query = `${url}?${new URLSearchParams({ card_id: cardId })}`
        const deadline = now() + Math.max(0, timeoutMs)
        for (;;) {
            let answer: unknown
            try {
                answer = await call(query)
            } catch (err) {
                gate.lastStatus = `status unreadable: ${(err as Error).message}`
                return false
            }
            if (!answer || typeof answer !== 'object' || (answer as { card_id?: unknown }).card_id !== cardId) {
                gate.lastStatus = `status for another card: ${JSON.stringify(answer)}`
                return false
            }
            const status = (answer as { status?: unknown }).status
            gate.lastStatus = String(status)
            if (status === 'approved') return true
            if (status !== 'pending') return false
            if (now() >= deadline) {
                gate.lastStatus = 'timed out while pending'
                return false
            }
            await sleep(pollMs)
        }
    }) as CloudPrepareGate
    gate.lastCardId = null
    gate.lastStatus = 'not sent'
    return gate
}
