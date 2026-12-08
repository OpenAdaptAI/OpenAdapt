import { createServer, type Server } from 'node:http'
import type { AddressInfo } from 'node:net'

const escape = (s: string) => s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`)

/**
 * A small contact form served on 127.0.0.1, for the example and the browser
 * test. `GET /contacts/new` shows the form; its Save button posts it to
 * `/contacts`, which stores the contact and shows it; `GET /contacts/<id>`
 * shows a stored contact again. `saveButtonId` can be changed to model a
 * redesign.
 */
export async function startDemoApp(): Promise<{
    url: string
    saved: Record<string, string>[]
    options: { saveButtonId: string }
    close(): Promise<void>
}> {
    const saved: Record<string, string>[] = []
    const options = { saveButtonId: 'save' }
    const server: Server = createServer(async (req, res) => {
        const url = new URL(req.url ?? '/', 'http://localhost')
        res.setHeader('Content-Type', 'text/html; charset=utf-8')
        if (req.method === 'GET' && url.pathname === '/contacts/new') {
            res.end(`<!doctype html><title>New contact</title><h1>New contact</h1>
<form method="post" action="/contacts">
<label>Name <input id="name" name="name"></label>
<label>Email <input id="email" name="email"></label>
<label>Contact ID <input id="contact-id" name="contact_id"></label>
<p>Fields marked * are required</p>
<button id="${escape(options.saveButtonId)}" type="submit">Save</button>
</form>`)
            return
        }
        if (req.method === 'POST' && url.pathname === '/contacts') {
            let body = ''
            for await (const chunk of req) body += chunk
            const form = Object.fromEntries(new URLSearchParams(body))
            saved.push(form)
            res.end(`<!doctype html><title>Saved</title><p>Contact saved.</p>
<dl><dt>Name</dt><dd>${escape(form.name ?? '')}</dd><dt>Email</dt><dd>${escape(form.email ?? '')}</dd>
<dt>ID</dt><dd>${escape(form.contact_id ?? '')}</dd></dl>`)
            return
        }
        const id = req.method === 'GET' ? /^\/contacts\/([^/]+)$/.exec(url.pathname)?.[1] : undefined
        const contact = id === undefined ? undefined : [...saved].reverse().find((r) => r.contact_id === decodeURIComponent(id))
        if (contact) {
            // Each value is tagged with the form field it was typed into, so a reopen can read it field by field.
            res.end(`<!doctype html><title>Contact</title><h1>Contact</h1>
<dl><dt>Name</dt><dd data-field="#name">${escape(contact.name ?? '')}</dd>
<dt>Email</dt><dd data-field="#email">${escape(contact.email ?? '')}</dd>
<dt>ID</dt><dd data-field="#contact-id">${escape(contact.contact_id ?? '')}</dd></dl>`)
            return
        }
        res.statusCode = 404
        res.end('not found')
    })
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    const { port } = server.address() as AddressInfo
    return {
        url: `http://127.0.0.1:${port}`,
        saved,
        options,
        close: () =>
            new Promise<void>((resolve) => {
                server.closeAllConnections()
                server.close(() => resolve())
            }),
    }
}
