import { mkdtempSync, rmSync } from 'node:fs'
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http'
import type { AddressInfo } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

import type { Driver } from '../src/autoCompile.js'
import { applyHeld, decideClaim, recordToWire, type HeldVerb, type LeaseRecord } from '../src/lease.js'

export function tempDir(t: { after(fn: () => void): void }): string {
    const dir = mkdtempSync(join(tmpdir(), 'wrap-ts-'))
    t.after(() => rmSync(dir, { recursive: true, force: true }))
    return dir
}

/** Playwright throws this when a selector never matches. */
export class TimeoutError extends Error {
    constructor(message: string) {
        super(message)
        this.name = 'TimeoutError'
    }
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))

/**
 * A contact form held in memory. Every driver made from one app shares its
 * saved records, the way browser tabs share one server. `selectors` and
 * `savedPage` can be changed between runs to model a redesign.
 */
export class FakeFormApp {
    selectors = { name: '#name', email: '#email', id: '#contact-id', save: '#save' }
    /** What the page shows after a save. */
    savedPage = (r: Record<string, string>) => `Contact saved. ${r.name} <${r.email}> ID ${r.id}`
    saveDelayMs = 0
    /** A field the store drops on save while the page still shows what was typed. */
    dropField: string | null = null
    /** False: the store keeps nothing, while the page still says saved. */
    persist = true
    /** Other selectors that reach a field (a second control bound to the same value). */
    fieldAliases: Record<string, 'name' | 'email' | 'id'> = {}
    /** Other selectors that reach the same Save button. */
    saveAliases: string[] = []
    /** A control that never saves (a tab). */
    tab = '#details-tab'
    tabClicks = 0
    saves: Record<string, string>[] = []
    saveClicks = 0
    saveAttempts = 0

    savesFor(id: string): number {
        return this.saves.filter((r) => r.id === id).length
    }

    /** The stored record for a contact id, as a detail page would show it. */
    recordText(id: string): string {
        const r = this.saves.filter((s) => s.id === id).pop()
        return r ? `Contact ${r.id}\nName: ${r.name ?? ''}\nEmail: ${r.email ?? ''}` : `No contact ${id}`
    }

    /**
     * How `recordFields` names fields: by the form's current selectors (a read
     * that follows a redesign), or by parameter name (an API read written in
     * the caller's code, which no redesign changes).
     */
    reopenKeys: 'selectors' | 'params' = 'selectors'

    /** The stored record's fields, or null: what a detail page or API read returns. */
    recordFields(id: string): Record<string, string> | null {
        const r = this.saves.filter((s) => s.id === id).pop()
        if (!r) return null
        if (this.reopenKeys === 'params') return { name: r.name ?? '', email: r.email ?? '', contact_id: r.id ?? '' }
        const out: Record<string, string> = {}
        for (const k of ['name', 'email', 'id'] as const) out[this.selectors[k]] = r[k] ?? ''
        return out
    }

    /** A driver over the app. `reopen: false` leaves out `reopenText`, as a screen-only driver would. */
    driver(options: { reopen?: boolean } = {}): Driver & { attempts: string[] } {
        const app = this
        let page: 'blank' | 'form' | 'saved' = 'blank'
        let fields: Record<string, string> = {}
        let last: Record<string, string> = {}
        const attempts: string[] = []
        const field = (sel: string): string | undefined =>
            (Object.entries(app.selectors) as [string, string][]).find(([k, v]) => k !== 'save' && v === sel)?.[0] ??
            app.fieldAliases[sel]
        return {
            attempts,
            goto(url: string) {
                if (!/\/contacts\/(new|[^/?#]+\/edit)$/.test(url)) throw new Error(`404 ${url}`)
                page = 'form'
                fields = {}
            },
            fill(target: string, value: string) {
                attempts.push(`fill ${target}`)
                const name = field(target)
                if (page !== 'form' || name === undefined) throw new TimeoutError(`waiting for locator('${target}')`)
                fields[name] = value
            },
            async click(target: string) {
                attempts.push(`click ${target}`)
                const isSave = target === app.selectors.save || app.saveAliases.includes(target)
                if (target === '#save' || isSave) app.saveAttempts += 1
                if (page === 'form' && target === app.tab) {
                    app.tabClicks += 1
                    return
                }
                if (page !== 'form' || !isSave) throw new TimeoutError(`waiting for locator('${target}')`)
                app.saveClicks += 1
                if (app.saveDelayMs) await sleep(app.saveDelayMs)
                last = { ...fields }
                const stored = { ...fields }
                if (app.dropField) delete stored[app.dropField]
                if (app.persist) app.saves.push(stored)
                page = 'saved'
            },
            html() {
                // Earlier saves show in a list, as on a real page: other people's values the repair agent must not see.
                const rows = app.saves.map((r) => `<li data-id="${r.id}">${r.name} &lt;${r.email}&gt;</li>`).join('')
                const input = (k: 'name' | 'email' | 'id', label: string) => {
                    const sel = app.selectors[k]
                    const attr = sel.startsWith('#') ? `id="${sel.slice(1)}"` : `name="${sel.replace(/^\[name="|"\]$/g, '')}"`
                    return `<label>${label}<input ${attr} type="text" value="${fields[k] ?? ''}"></label>`
                }
                return (
                    `<html><head><script>window.user = "${last.name ?? ''}"</script></head><body>` +
                    `<ul class="recent">${rows}</ul><form>${input('name', 'Name')}${input('email', 'Email')}${input('id', 'Contact ID')}` +
                    `<button id="${app.selectors.save.slice(1)}">Save</button></form></body></html>`
                )
            },
            screenText() {
                if (page === 'form') return 'New contact\nName\nEmail\nContact ID\nFields marked * are required\nSave'
                if (page === 'saved') return app.savedPage(last)
                return ''
            },
            ...(options.reopen !== false ? { reopenText: (p: Record<string, string | number | boolean>) => app.recordFields(String(p.contact_id)) } : {}),
        }
    }
}

/** Fills the form from params and saves it: what an LLM agent would do on Run 1. */
/** The new-contact form's fields and Save button: the same controls for every record. */
export const FORM_TARGETS: readonly string[] = ['#name', '#email', '#contact-id', '#save']

export function formAgent(base = 'http://app.test') {
    const agent = async (
        d: { goto(u: string): Promise<unknown>; fill(t: string, v: string): Promise<unknown>; submit(t: string): Promise<void> },
        p: Record<string, string | number | boolean>,
    ) => {
        agent.calls += 1
        await d.goto(`${base}/contacts/new`)
        await d.fill('#name', String(p.name))
        await d.fill('#email', String(p.email))
        await d.fill('#contact-id', String(p.contact_id))
        await d.submit('#save')
    }
    agent.calls = 0
    return agent
}

export async function listen(server: Server): Promise<string> {
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    const { port } = server.address() as AddressInfo
    return `http://127.0.0.1:${port}`
}

export function close(server: Server): Promise<void> {
    return new Promise((resolve) => {
        server.closeAllConnections()
        server.close(() => resolve())
    })
}

export async function readJson(req: IncomingMessage): Promise<unknown> {
    let body = ''
    for await (const chunk of req) body += chunk
    return body ? JSON.parse(body) : null
}

export function sendJson(res: ServerResponse, status: number, payload: unknown): void {
    res.writeHead(status, { 'Content-Type': 'application/json' })
    res.end(JSON.stringify(payload))
}

/** What openadapt-cloud's lease API accepts, restated here so the tests hold the client to it. */
export const CONTRACT = {
    itemKey: /^[0-9a-f]{64}$/,
    app: /^[a-z0-9][a-z0-9._:-]{0,99}$/,
    holder: /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/,
    note: /^[A-Za-z0-9_.:-]{0,64}$/,
    ttl: { min: 1, max: 3600 },
}

/** Every request body or query the server saw, for contract checks. */
export interface SeenRequest {
    verb: string
    body: Record<string, unknown>
}

/**
 * A lease server that holds RemoteWorkLease to openadapt-cloud's lease API
 * contract, with the same rules (decideClaim / applyHeld) over an in-memory
 * table. It refuses what that API refuses: an item key that isn't 64 lowercase
 * hex (422), an app that isn't a lowercase code, a note that isn't a short
 * code (422), a ttl_s outside 1..3600, a fence that isn't a positive
 * integer. It answers the way that API does: ISO-8601 times, `granted` on a
 * claim, `expires_at: null` when not granted, and `{ok: false, reason,
 * record}` with 409 (404 for an unknown item) on a refused fenced call. For
 * tests only.
 */
export function leaseServer(options: { apiKey?: string } = {}) {
    const rows = new Map<string, LeaseRecord>()
    const auth: string[] = []
    const seen: SeenRequest[] = []
    const rejected: string[] = []
    const refuse = (res: ServerResponse, status: number, error: string) => {
        rejected.push(error)
        sendJson(res, status, { error })
    }
    const server = createServer(async (req, res) => {
        auth.push(String(req.headers.authorization ?? ''))
        if (options.apiKey && req.headers.authorization !== `Bearer ${options.apiKey}`) return sendJson(res, 401, { error: 'unauthorized' })
        const url = new URL(req.url ?? '/', 'http://x')
        const verb = url.pathname.replace('/api/v1/leases/', '')
        const now = Date.now()
        const b: Record<string, unknown> =
            req.method === 'GET' ? Object.fromEntries(url.searchParams) : ((await readJson(req)) as Record<string, unknown>)
        seen.push({ verb, body: b })
        if (typeof b.app !== 'string' || !CONTRACT.app.test(b.app)) return refuse(res, 400, 'bad app')
        if (typeof b.item_key !== 'string' || !CONTRACT.itemKey.test(b.item_key)) return refuse(res, 422, 'bad item_key')
        const key = `${b.app}\n${b.item_key}`
        const wire = (rec: LeaseRecord | null | undefined) => (rec ? recordToWire(rec) : null)
        if (req.method === 'GET' && verb === 'status') return sendJson(res, 200, { app: b.app, item_key: b.item_key, record: wire(rows.get(key)) })
        if (typeof b.holder !== 'string' || !CONTRACT.holder.test(b.holder)) return refuse(res, 400, 'bad holder')
        if (b.note !== undefined && (typeof b.note !== 'string' || !CONTRACT.note.test(b.note))) return refuse(res, 422, 'bad note')
        if (b.ttl_s !== undefined && (typeof b.ttl_s !== 'number' || b.ttl_s < CONTRACT.ttl.min || b.ttl_s > CONTRACT.ttl.max)) {
            return refuse(res, 400, 'bad ttl_s')
        }
        const ttlMs = (typeof b.ttl_s === 'number' ? b.ttl_s : 60) * 1000
        if (verb === 'claim') {
            const { claim, next } = decideClaim(rows.get(key) ?? null, b.app, b.item_key, b.holder, now, ttlMs)
            if (next) rows.set(key, next)
            const granted = claim.decision === 'GRANTED' || claim.decision === 'TAKEOVER'
            return sendJson(res, 200, {
                app: b.app,
                item_key: b.item_key,
                holder: b.holder,
                decision: claim.decision,
                granted,
                fence: claim.fence,
                expires_at: granted ? new Date(claim.expiresAt).toISOString() : null,
                previous_holder: claim.previousHolder,
                record: wire(claim.record),
            })
        }
        if (typeof b.fence !== 'number' || !Number.isSafeInteger(b.fence) || b.fence < 1) return refuse(res, 400, 'bad fence')
        if (verb === 'release' && b.even_if_uncertain !== undefined && typeof b.even_if_uncertain !== 'boolean') {
            return refuse(res, 400, 'bad even_if_uncertain')
        }
        const before = rows.get(key) ?? null
        const next = applyHeld(before, { holder: b.holder, fence: b.fence }, verb as HeldVerb, now, {
            ttlMs,
            note: String(b.note ?? ''),
            evenIfUncertain: b.even_if_uncertain === true,
        })
        if (next === null) {
            // The reasons openadapt-cloud's workLeaseRoutes.ts gives.
            let reason = !before ? 'not_found' : before.state !== 'PENDING' ? 'not_pending' : before.holder !== b.holder || before.fence !== b.fence ? 'stale_fence' : before.uncertain ? 'uncertain' : 'refused'
            if (verb === 'reserve' && reason === 'uncertain') reason = 'already_uncertain'
            else if (verb === 'reserve' && reason === 'refused' && before && before.expiresAt <= now) reason = 'expired'
            return sendJson(res, before ? 409 : 404, { ok: false, error: 'lease_refused', reason, record: wire(before) })
        }
        rows.set(key, next)
        return sendJson(res, 200, { ok: true, record: wire(next) })
    })
    return { server, rows, auth, seen, rejected }
}
