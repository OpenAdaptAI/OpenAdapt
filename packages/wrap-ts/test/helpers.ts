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

    /** A driver over the app. `reopen: false` leaves out `reopenText`, as a screen-only driver would. */
    driver(options: { reopen?: boolean } = {}): Driver & { attempts: string[] } {
        const app = this
        let page: 'blank' | 'form' | 'saved' = 'blank'
        let fields: Record<string, string> = {}
        let last: Record<string, string> = {}
        const attempts: string[] = []
        const field = (sel: string): string | undefined =>
            (Object.entries(app.selectors) as [string, string][]).find(([k, v]) => k !== 'save' && v === sel)?.[0]
        return {
            attempts,
            goto(url: string) {
                if (!url.endsWith('/contacts/new')) throw new Error(`404 ${url}`)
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
                if (target === '#save' || target === app.selectors.save) app.saveAttempts += 1
                if (page !== 'form' || target !== app.selectors.save) throw new TimeoutError(`waiting for locator('${target}')`)
                app.saveClicks += 1
                if (app.saveDelayMs) await sleep(app.saveDelayMs)
                last = { ...fields }
                const stored = { ...fields }
                if (app.dropField) delete stored[app.dropField]
                app.saves.push(stored)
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
            ...(options.reopen !== false ? { reopenText: (p: Record<string, string | number | boolean>) => app.recordText(String(p.contact_id)) } : {}),
        }
    }
}

/** Fills the form from params and saves it: what an LLM agent would do on Run 1. */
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

/**
 * A lease server that answers RemoteWorkLease's protocol, with the same rules
 * (decideClaim / applyHeld) over an in-memory table. For tests only.
 */
export function leaseServer(options: { apiKey?: string } = {}) {
    const rows = new Map<string, LeaseRecord>()
    const auth: string[] = []
    const server = createServer(async (req, res) => {
        auth.push(String(req.headers.authorization ?? ''))
        if (options.apiKey && req.headers.authorization !== `Bearer ${options.apiKey}`) return sendJson(res, 401, { error: 'unauthorized' })
        const url = new URL(req.url ?? '/', 'http://x')
        const verb = url.pathname.replace('/api/v1/leases/', '')
        const now = Date.now()
        if (req.method === 'GET' && verb === 'status') {
            const rec = rows.get(`${url.searchParams.get('app')}\n${url.searchParams.get('item_key')}`) ?? null
            return sendJson(res, 200, { record: rec && recordToWire(rec) })
        }
        const b = (await readJson(req)) as Record<string, unknown>
        const key = `${b.app}\n${b.item_key}`
        if (verb === 'claim') {
            const { claim, next } = decideClaim(rows.get(key) ?? null, String(b.app), String(b.item_key), String(b.holder), now, Number(b.ttl_s) * 1000)
            if (next) rows.set(key, next)
            return sendJson(res, 200, {
                decision: claim.decision,
                fence: claim.fence,
                expires_at: claim.expiresAt / 1000,
                previous_holder: claim.previousHolder,
                record: claim.record && recordToWire(claim.record),
            })
        }
        const next = applyHeld(rows.get(key) ?? null, { holder: String(b.holder), fence: Number(b.fence) }, verb as HeldVerb, now, {
            ttlMs: Number(b.ttl_s ?? 0) * 1000,
            note: String(b.note ?? ''),
            evenIfUncertain: Boolean(b.even_if_uncertain),
        })
        if (next === null) return sendJson(res, 409, { ok: false })
        rows.set(key, next)
        return sendJson(res, 200, { ok: true })
    })
    return { server, rows, auth }
}
