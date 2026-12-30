// One run's Seal: the signed report of a run, drawn as a living object from
// that report (./SealArt.jsx), with its own chrome. openadapt.ai shows each
// published run's at /seals/<seal id>; the offline viewer (../viewer) shows
// the run on this computer from the files embedded in one HTML file.
//
// On load the Seal assembles and the browser checks the run's Ed25519 Seal
// over the exact report file (lib/receiptCheck.mjs). The visitor can then play
// the run: one frame index (lib/sealReplay.mjs) drives everything at once, the
// lit ring and its playhead, the "Step X of Y" line, the step table, the
// spotlights (the first right-record check, the first screen check, the save
// and its read-backs, a stop) and the program map below. Scrubbing, "Next
// highlight", the keys and pointing at a step all move that same index.
//
// Reduced motion: nothing moves on its own (no assembly, sweep, parallax or
// glow), and the page opens on the finished Seal with "Play the run". What the
// visitor starts still plays, as fades and colour changes.
//
// Layout: one screen, like an app. From 900 px wide, the program map fills the
// left pane (drag or arrow-key the divider; "Expand map" gives it the whole
// width), the Seal and the verdict sit top right, and the details sit bottom
// right in four tabs: Summary (the counts and the signature check), Steps
// (every step), Evidence (the picked step: its checks, pictures and
// read-backs) and Raw (the signed fields, the files and the commands). Picking
// a step on the map, the ring or the list opens its evidence. Narrower, the
// page stacks: the Seal and the verdict, then the tabs, with the map as a
// fifth tab. The verdict stays in the top bar at every width and on every
// tab. The URL's fragment keeps the tab and the step (#tab=evidence&step=6),
// so a link can open one step.
//
// Theme: light or dark from the shared semantic roles (--oa-*), which the host
// provides (openadapt.ai's stylesheet; the offline viewer inlines it). The
// visitor's choice is the `data-theme` attribute on <html> and `oa-theme` in
// local storage, the same as openadapt.ai's own switch; with no choice, the
// system setting.
//
// Data: `seal`, the run's props (lib/sealProps.mjs sealPageProps). The host's
// own parts come in `host`, all optional:
//   loadFiles()  the run's files as the check reads them (default: fetch the
//                paths in seal.files, lib/sealFiles.mjs)
//   Link         the host's link component (default: a plain <a>)
//   links        { home: {href, label}, programMap: {href, label}, docs, keys: {href, label},
//                  file(name) -> href of one of the run's files, or null }
//   map          { kicker, title, resolveMedia(ref) } for the program workbench
//   copyHref     the page's own address, for "Copy link" (none: no button)
//   live         ask the network once the offline proof passes: Rekor's live
//                entry and GitHub's key list (default true; the viewer: false)
//   kicker, footer, trustWords (how the verdict names the key: "signed by
//   the pinned key"; the offline viewer: "checked against your computer's
//   signing key"), unchanged ("The published files are unchanged; this was a
//   copy in your browser."), signer ('this_computer' or 'demo'), signerLabel
//   (the exact signer line once the signature verifies, e.g. "Signed by the
//   computer that ran it · key 1a2b3c4d"), onEvent(name, props) (telemetry:
//   'verify_click', 'share_copied'), mediaNote
//   (the caption under a step's screenshots), canonicalOrigin (rewritten to this page's origin
//   in the commands)
// No <head>: the host sets the title (sealPageMeta).
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { checkReceipt } from '../lib/receiptCheck.mjs'
import { verifyReceipt } from '../lib/receiptRecord.mjs'
import { canonicalJson, sha256Hex } from '../lib/localSeal.mjs'
import { sealSha256 } from '../lib/sealAnchor.mjs'
import { loadSealFiles } from '../lib/sealFiles.mjs'
import { applyTamper } from '../lib/sealTamper.mjs'
import { checkReceiptAnchor, checkWitnesses } from '../lib/sealWitnesses.mjs'
import { rekorLiveMatch } from '../lib/rekorLive.mjs'
import { frameOfStep, litAt, nextHighlight, replayFrames } from '../lib/sealReplay.mjs'
import { authorizedLine as authorizedWords, checkGithubIdentity } from '../lib/runAuthorization.mjs'
import { runDate } from '../lib/sealDates.mjs'
import { sealOutcomeLine } from '../lib/sealOutcome.mjs'
import { signerLine } from '../lib/signerLine.mjs'
import { hostEmitter, verifyClickProps } from '../lib/hostEvents.mjs'
import SealArt from './SealArt.jsx'
import HashLine from './HashLine.jsx'
import OpenAdaptMark from './OpenAdaptMark.jsx'
import SealMap from './SealMap.jsx'
import { Player, RecordTable, StepList, StepPanel } from './SealPageParts.jsx'
import s from './SealPage.module.css'

const BUILD_MS = 3400
const SWEEP_MS = 1700

// Each failure, in words a reader can act on. The code shows beside it.
const REASONS = {
    subject_mismatch: "The report doesn't match the SHA-256 the receipt signed.",
    bad_signature: "The Ed25519 signature doesn't match the signed fields.",
    malformed: "The receipt file isn't well formed.",
    unknown_key: "The receipt names a key this site doesn't pin.",
    revoked_key: 'The receipt names a revoked key.',
    key_mismatch: "The key in the receipt isn't the key this site pins.",
    ambiguous_key: 'The pinned key list names this key twice.',
}
const reasonText = (reason) =>
    REASONS[reason] ||
    (String(reason).startsWith('anchor_')
        ? "The public log's record doesn't back this signature."
        : String(reason).startsWith('auth')
          ? "The authorization doesn't cover this run."
          : 'The check failed.')

const secs = (ms) => `${(ms / 1000).toFixed(1)} s`
const cap = (t) => (t ? t.charAt(0).toUpperCase() + t.slice(1) : t)

function usePrefersReducedMotion() {
    const [reduced, setReduced] = useState(false)
    useEffect(() => {
        const mq = window.matchMedia('(prefers-reduced-motion: reduce)')
        const update = () => setReduced(mq.matches)
        update()
        mq.addEventListener('change', update)
        return () => mq.removeEventListener('change', update)
    }, [])
    return reduced
}

function useMediaQuery(query) {
    const [match, setMatch] = useState(false)
    useEffect(() => {
        const mq = window.matchMedia(query)
        const update = () => setMatch(mq.matches)
        update()
        mq.addEventListener('change', update)
        return () => mq.removeEventListener('change', update)
    }, [query])
    return match
}

const THEME_KEY = 'oa-theme'
const storedTheme = () => {
    try {
        const v = window.localStorage.getItem(THEME_KEY)
        return v === 'light' || v === 'dark' ? v : null
    } catch {
        return null
    }
}
const systemTheme = () => (window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark')
const htmlTheme = () => {
    const v = document.documentElement.getAttribute('data-theme')
    return v === 'light' || v === 'dark' ? v : null
}

// The page's theme: <html data-theme> when the host set one, else the saved
// choice, else the system's; it follows the system until the visitor picks.
// `own`: this page owns <html> (its own chrome), so it writes the attribute.
function useTheme(own) {
    const [theme, setTheme] = useState('dark')
    useEffect(() => {
        const resolve = () => htmlTheme() || storedTheme() || systemTheme()
        const apply = () => {
            const next = resolve()
            if (own && !htmlTheme()) document.documentElement.setAttribute('data-theme', next)
            setTheme(next)
        }
        apply()
        const mq = window.matchMedia('(prefers-color-scheme: light)')
        const onSystem = () => {
            if (storedTheme()) return
            if (own) document.documentElement.setAttribute('data-theme', systemTheme())
            apply()
        }
        mq.addEventListener('change', onSystem)
        const mo = new MutationObserver(() => setTheme(resolve()))
        mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
        return () => {
            mq.removeEventListener('change', onSystem)
            mo.disconnect()
        }
    }, [own])
    const flip = useCallback(() => {
        const next = theme === 'dark' ? 'light' : 'dark'
        document.documentElement.setAttribute('data-theme', next)
        const meta = document.querySelector('meta[name="theme-color"]')
        if (meta) meta.setAttribute('content', next === 'light' ? '#ffffff' : '#05080d')
        try {
            window.localStorage.setItem(THEME_KEY, next)
        } catch {
            // Storage can be refused (a private window); the switch still works for this visit.
        }
        setTheme(next)
    }, [theme])
    return [theme, flip]
}

// The tab and step in the URL's fragment: #tab=evidence&step=6 (step from 1).
const TABS = ['summary', 'steps', 'evidence', 'raw']
const TAB_LABELS = { summary: 'Summary', program: 'Program', steps: 'Steps', evidence: 'Evidence', raw: 'Raw' }
function readFragment(stepCount) {
    const params = new URLSearchParams(window.location.hash.replace(/^#/, ''))
    const tab = params.get('tab')
    const n = Number.parseInt(params.get('step') || '', 10)
    return {
        tab: TABS.includes(tab) || tab === 'program' ? tab : null,
        step: Number.isInteger(n) && n >= 1 && n <= stepCount ? n - 1 : null,
    }
}
function fragmentOf(tab, step) {
    const parts = []
    if (tab && tab !== 'summary') parts.push(`tab=${tab}`)
    if (step != null) parts.push(`step=${step + 1}`)
    return parts.length ? `#${parts.join('&')}` : ''
}

// Pointer parallax: the Seal's layers shift with the pointer, eased each frame.
function useParallax(ref, enabled) {
    useEffect(() => {
        const el = ref.current
        if (!el || !enabled) return undefined
        if (!window.matchMedia('(hover: hover) and (pointer: fine)').matches) return undefined
        let tx = 0
        let ty = 0
        let x = 0
        let y = 0
        let frame = 0
        const tick = () => {
            x += (tx - x) * 0.08
            y += (ty - y) * 0.08
            el.style.setProperty('--px', x.toFixed(4))
            el.style.setProperty('--py', y.toFixed(4))
            frame = Math.abs(tx - x) + Math.abs(ty - y) > 0.0008 ? requestAnimationFrame(tick) : 0
        }
        const move = (e) => {
            const r = el.getBoundingClientRect()
            tx = Math.max(-1, Math.min(1, ((e.clientX - r.left) / r.width) * 2 - 1))
            ty = Math.max(-1, Math.min(1, ((e.clientY - r.top) / r.height) * 2 - 1))
            if (!frame) frame = requestAnimationFrame(tick)
        }
        const leave = () => {
            tx = 0
            ty = 0
            if (!frame) frame = requestAnimationFrame(tick)
        }
        window.addEventListener('pointermove', move, { passive: true })
        document.documentElement.addEventListener('pointerleave', leave)
        return () => {
            window.removeEventListener('pointermove', move)
            document.documentElement.removeEventListener('pointerleave', leave)
            cancelAnimationFrame(frame)
            el.style.removeProperty('--px')
            el.style.removeProperty('--py')
        }
    }, [ref, enabled])
}

/** The page's title and description, for the host's <head>. */
export function sealPageMeta(page) {
    const c = page.rings.counts
    return {
        title: `${page.label} · ${page.job} · OpenAdapt Receipt`,
        description: `${page.app}, ${page.job}: ${page.label}. ${c.stepsPassed} of ${c.steps} steps, ${c.checksPassed} of ${c.checks} screen checks${c.readbacksPassed ? `, ${c.readbacksPassed} of ${c.readbacks} record checks confirmed` : ''}. A signed run report you can check in your browser.`,
    }
}

export default function SealPage({ seal: page, host = {} }) {
    const {
        loadFiles = null,
        Link = 'a',
        links = {},
        copyHref = null,
        live: liveChecks = true,
        kicker: hostKicker = null,
        footer = null,
        trustWords = 'signed by the pinned key',
        unchanged = 'The published files are unchanged; this was a copy in your browser.',
        canonicalOrigin = null,
        chrome = true,
        map = {},
        // Who signed it, as the host knows from its pinned keys: 'this_computer'
        // only when the host checked against this computer's own key, or 'demo'.
        // Trust-label class: no claim the host didn't make, so the default
        // names no signer.
        signer: signerRole = null,
        // The host's exact words for a verified signer, in place of the defaults.
        signerLabel = null,
        // onEvent(name, props): the host's telemetry, told of 'verify_click'
        // ({ mode: 'verify' | 'restore' | 'tamper', tamper_id? }) and
        // 'share_copied' ({ kind: 'link' }). It never changes what the page does.
        onEvent = null,
        // Screenshots are never part of a receipt; a host shows them only from a local run folder.
        mediaNote = "From this computer's run folder: not part of the receipt, never uploaded",
    } = host
    const {
        rings,
        seal,
        tone,
        label,
        line,
        job,
        app,
        startedAt,
        stopReason,
        media,
        tamper,
        runs,
        referral,
        referrals,
        files,
        keys,
        authorization,
        authorizedLine: claimedLine,
        authTiming: givenTiming,
        stopNote,
        program,
        commands: canonicalCommands = null,
        irisSeed: publishedSeed,
    } = page
    const reduced = usePrefersReducedMotion()
    const [phase, setPhase] = useState('build')
    const [result, setResult] = useState(null)
    const [digest, setDigest] = useState(null)
    // The iris is drawn from the files actually checked: the published ones, or a changed copy.
    const [seed, setSeed] = useState(publishedSeed)
    const hasWitness = Boolean(files.anchor || files.receiptAnchor || files.tsa)
    const [witness, setWitness] = useState(null)
    const [live, setLive] = useState(null)
    const [change, setChange] = useState(null)
    const [anotherOpen, setAnotherOpen] = useState(false)
    const [selected, setSelected] = useState(null)
    const [hovered, setHovered] = useState(null)
    const [focusIndex, setFocusIndex] = useState(0)
    const [ring, setRing] = useState(null)
    const [copied, setCopied] = useState(false)
    const [commands, setCommands] = useState(canonicalCommands)
    const [theme, flipTheme] = useTheme(chrome)
    // The split view from 900 px; below it, one column with the map as a tab.
    const wide = useMediaQuery('(min-width: 900px)')
    const [tab, setTab] = useState('summary')
    const [mapOpened, setMapOpened] = useState(false)
    const [expanded, setExpanded] = useState(false)
    const [split, setSplit] = useState(50)
    const [hashReady, setHashReady] = useState(false)
    const filesRef = useRef(null)
    const stageRef = useRef(null)
    const runId = useRef(0)
    useParallax(stageRef, !reduced)
    const tiltRef = useRef(null)

    // The replay: one index into the run's frames is the only playback state.
    const frames = useMemo(() => replayFrames(rings), [rings])
    const [frame, setFrame] = useState(null) // null: not replaying
    const [playing, setPlaying] = useState(false)
    const [speed, setSpeed] = useState(1)
    const replaying = frame !== null
    const current = replaying ? frames[frame] : null
    const lit = useMemo(() => (current ? litAt(current, rings) : null), [current, rings])

    // The page's own chrome: the theme's canvas under the app, edge to edge.
    useEffect(() => {
        if (!chrome) return undefined
        const { body, documentElement: html } = document
        const prev = [body.style.background, html.style.background]
        body.style.background = 'var(--oa-canvas)'
        html.style.background = 'var(--oa-canvas)'
        return () => {
            body.style.background = prev[0]
            html.style.background = prev[1]
        }
    }, [chrome])

    // The divider's place, kept for this visitor (local storage, if allowed).
    useEffect(() => {
        try {
            const v = Number(window.localStorage.getItem('oa-seal-split'))
            if (v >= 30 && v <= 70) setSplit(v)
        } catch {
            // No storage: the default split.
        }
    }, [])
    const saveSplit = useCallback((v) => {
        const next = Math.max(30, Math.min(70, Math.round(v)))
        setSplit(next)
        try {
            window.localStorage.setItem('oa-seal-split', String(next))
        } catch {
            // No storage: the split holds for this visit.
        }
    }, [])

    // The tab and step from the URL's fragment, on load and when it changes.
    useEffect(() => {
        const load = () => {
            const f = readFragment(rings.steps.length)
            if (f.tab) setTab(f.tab)
            if (f.step != null) {
                setSelected(f.step)
                setFocusIndex(f.step)
                if (!f.tab) setTab('evidence')
            }
        }
        load()
        setHashReady(true)
        window.addEventListener('hashchange', load)
        return () => window.removeEventListener('hashchange', load)
    }, [rings.steps.length])
    useEffect(() => {
        if (tab === 'program') setMapOpened(true)
    }, [tab])

    // The command fetches the files from the site serving this page (a preview or openadapt.ai).
    useEffect(() => {
        const origin = window.location.origin
        if (canonicalCommands && canonicalOrigin && /^https?:/.test(origin) && origin !== canonicalOrigin)
            setCommands(canonicalCommands.split(canonicalOrigin).join(origin))
    }, [canonicalCommands, canonicalOrigin])

    // The receipt (record/run/v1) is checked first; seal.json is the older
    // format. The receipt must name the exact report bytes on the page.
    const withRecord = async (legacyResult, copy, required) => {
        // Dropped-requirement class: the receipt never overrides a required
        // check that failed (authorization, anchor), and can't stand in for
        // one the older seal would have carried.
        if (legacyResult.sealOk && !legacyResult.ok) return { ...legacyResult, record: null }
        if (!legacyResult.sealOk && (required.anchor || required.authorization))
            return { ...legacyResult, ok: false, reason: required.authorization ? 'auth_missing' : 'anchor_missing', record: null }
        // A receipt is here but no registry names its signer's role: it is
        // never verified by the older seal beside it.
        if (!copy.receiptKeys) return { ...legacyResult, ok: false, reason: 'unknown_key', record: null }
        let doc
        try {
            doc = JSON.parse(copy.receiptText)
        } catch {
            return { ...legacyResult, ok: false, reason: 'malformed', record: null }
        }
        const record = await verifyReceipt(doc, copy.receiptKeys)
        if (!record.ok) return { ...legacyResult, ok: false, reason: record.reason, record }
        const reportHex = await sha256Hex(copy.report)
        const named = record.statement.subject.find((x) => x.name === 'report.json')
        if (!named || named.digest.sha256 !== reportHex) return { ...legacyResult, ok: false, reason: 'subject_mismatch', subject: { sha256: reportHex }, record }
        if (copy.receiptAnchorText != null) {
            const anchorResult = await checkReceiptAnchor(doc, copy.receiptAnchorText, copy.receiptKeys, record.signers)
            if (!anchorResult.ok) {
                const reason = anchorResult.reason || 'inconsistent'
                return {
                    ...legacyResult,
                    ok: false,
                    reason,
                    subject: { sha256: reportHex },
                    record: { ...record, ok: false, reason, signerLines: ["Not verified: the public log entry doesn't verify for this receipt"] },
                    receiptAnchor: anchorResult,
                }
            }
            const when = new Date(anchorResult.integratedTime * 1000).toISOString().replace(/\.\d+Z$/, 'Z')
            return {
                ...legacyResult,
                ok: true,
                reason: null,
                subject: { sha256: reportHex },
                record: { ...record, signerLines: [...record.signerLines, `Logged publicly at ${when}`] },
                receiptAnchor: anchorResult,
            }
        }
        return { ...legacyResult, ok: true, reason: null, subject: { sha256: reportHex }, record }
    }

    const verify = useCallback(
        async (option) => {
            const id = ++runId.current
            setChange(option || null)
            setResult(null)
            setDigest(null)
            setWitness(null)
            setFrame(null)
            setPlaying(false)
            setPhase('verify')
            const swept = new Promise((r) => setTimeout(r, reduced ? 0 : SWEEP_MS))
            let next
            let seen = null
            try {
                filesRef.current = filesRef.current || (await (loadFiles ? loadFiles() : loadSealFiles(files, authorization)))
                const copy = option ? applyTamper(filesRef.current, option) : filesRef.current
                const required = { anchor: Boolean(files.anchor), authorization: Boolean(authorization) }
                next =
                    copy.sealText != null
                        ? await checkReceipt(copy, keys, {
                              requireAnchor: required.anchor,
                              requireAuthorization: required.authorization,
                          })
                        : { ok: false, sealOk: false, reason: 'malformed', steps: [] }
                if (copy.receiptText) next = await withRecord(next, copy, required)
                if (hasWitness) {
                    if (next.receiptAnchor && !copy.tsaText) seen = { rekor: next.receiptAnchor, tsa: null }
                    else {
                        seen = await checkWitnesses(copy, keys)
                        if (next.receiptAnchor) seen = { ...seen, rekor: next.receiptAnchor }
                    }
                }
                try {
                    const docDigest =
                        copy.sealText != null
                            ? await sealSha256(JSON.parse(copy.sealText))
                            : await sha256Hex(new TextEncoder().encode(canonicalJson(JSON.parse(copy.receiptText))))
                    const nextSeed = await sha256Hex(new TextEncoder().encode(`${await sha256Hex(copy.report)}${docDigest}`))
                    if (id === runId.current) setSeed(nextSeed)
                } catch {
                    // A Seal file that doesn't parse keeps the last picture; the verdict says why.
                }
            } catch {
                next = { ok: false, reason: 'not_loaded', steps: [] }
            }
            // The digest resolves on screen during the sweep; the verdict waits for it.
            if (id === runId.current) setDigest(next.subject?.sha256 ?? null)
            await swept
            if (id !== runId.current) return
            setWitness(seen)
            setResult(next)
            setPhase(next.ok ? 'valid' : next.reason === 'unsupported' || next.reason === 'not_loaded' ? 'rest' : 'broken')
        },
        [files, keys, authorization, reduced, hasWitness, loadFiles]
    )

    // Who signed the authorization: "@login" only when GitHub itself lists the
    // signing key for that login, asked live; until then, a self-asserted claim.
    const [identity, setIdentity] = useState('unverified')
    useEffect(() => {
        if (!liveChecks || !authorization || !result?.ok || !result.authorizedBy?.publicKey) return
        let gone = false
        checkGithubIdentity(authorization.login, result.authorizedBy.publicKey).then((r) => {
            if (!gone) setIdentity(r)
        })
        return () => {
            gone = true
        }
    }, [authorization, result, liveChecks])
    // The order of authorization and run, given by the host or found by the check.
    const authTiming = givenTiming ?? result?.timing ?? null
    const timed = authTiming === 'before_run' || authTiming === 'after_run'
    const authorizedLine =
        authorization && (claimedLine || (timed && result?.ok))
            ? authorizedWords(authorization.login, authTiming, authorization.anchorTime ?? result?.authAnchorTime, identity)
            : null

    // A second look at the log entry, live from the pinned Rekor host, once the
    // offline proof has passed. Any failure leaves the offline proof standing.
    const liveAsked = useRef(false)
    useEffect(() => {
        if (!liveChecks || !witness?.rekor?.ok || change || liveAsked.current) return
        liveAsked.current = true
        setLive('checking')
        rekorLiveMatch(witness.rekor.entry).then(setLive)
    }, [witness, change, liveChecks])

    // On load: assemble, then verify. Reduced motion: the finished Seal, verified at once.
    useEffect(() => {
        if (reduced) setPhase('rest')
        const t = setTimeout(() => verify(null), reduced ? 0 : BUILD_MS + 450)
        return () => clearTimeout(t)
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [reduced])

    // The clock: each frame holds for its dwell, then the next one shows.
    useEffect(() => {
        if (!replaying || !playing) return undefined
        if (frame >= frames.length - 1) {
            setPlaying(false)
            return undefined
        }
        const t = setTimeout(() => setFrame((f) => Math.min(frames.length - 1, f + 1)), frames[frame].dwell / speed)
        return () => clearTimeout(t)
    }, [replaying, playing, frame, frames, speed])

    const play = useCallback(() => {
        runId.current += 1
        setChange(null)
        setPhase('replay')
        setSelected(null)
        setHovered(null)
        setTab((t) => (t === 'program' ? t : 'evidence'))
        setFrame((f) => (f === null || f >= frames.length - 1 ? 0 : f))
        setPlaying(true)
    }, [frames.length])
    const seek = useCallback(
        (f, keepPlaying = false) => {
            setPhase('replay')
            setFrame(Math.max(0, Math.min(frames.length - 1, f)))
            if (!keepPlaying) setPlaying(false)
        },
        [frames.length]
    )
    const stopReplay = () => {
        setFrame(null)
        setPlaying(false)
        setPhase(result?.ok ? 'valid' : result ? 'broken' : 'rest')
    }
    const toNextHighlight = () => seek(nextHighlight(frames, frame ?? -1), playing)
    const stepBy = (d) => {
        const at = current ? current.step : -1
        const target = Math.max(0, Math.min(frames.at(-1).step, at + d))
        seek(frameOfStep(frames, target))
    }

    // Keys for the replay, anywhere on the page but in a form field: Space plays
    // or pauses, the arrows step, Shift+Right goes to the next highlight.
    useEffect(() => {
        const onKey = (e) => {
            const t = e.target
            if (t && (t.closest?.('input, textarea, select, [contenteditable]') || e.metaKey || e.ctrlKey || e.altKey)) return
            // Widgets with their own arrow keys keep them: the tabs, the divider,
            // the step list and the program map.
            const inWidget = Boolean(t?.closest?.('[role="tablist"], [role="separator"], [data-steplist], .opg-root'))
            const onButton = t?.closest?.('button, a, summary')
            if (inWidget && e.key !== 'j' && e.key !== 'k') return
            if (e.key === ' ' && !onButton && !t?.closest?.('[data-step]')) {
                e.preventDefault()
                if (playing) setPlaying(false)
                else play()
            } else if (replaying && e.key === 'ArrowRight' && !t?.closest?.('[data-step]')) {
                e.preventDefault()
                if (e.shiftKey) toNextHighlight()
                else stepBy(1)
            } else if (replaying && e.key === 'ArrowLeft' && !t?.closest?.('[data-step]')) {
                e.preventDefault()
                stepBy(-1)
            } else if (replaying && e.key === 'Escape') stopReplay()
            else if ((e.key === 'j' || e.key === 'k') && !e.shiftKey) {
                // j and k: the next or the previous step, from anywhere but a field.
                e.preventDefault()
                const d = e.key === 'j' ? 1 : -1
                if (replaying) stepBy(d)
                else {
                    const n = rings.steps.length
                    const at = selected ?? (d > 0 ? -1 : n)
                    pick(Math.max(0, Math.min(n - 1, at + d)))
                }
            }
        }
        window.addEventListener('keydown', onKey)
        return () => window.removeEventListener('keydown', onKey)
    })

    // The step the page shows: the replay's, else the one picked or pointed at.
    const shown = replaying ? current.step : (selected ?? hovered)
    const step = shown != null ? rings.steps[shown] : null

    const onActive = useCallback(
        (i, how = {}) => {
            if (how.focus) setFocusIndex(i)
            // During a replay, pointing at a step moves the replay there (the same index).
            if (frame !== null) seek(frameOfStep(frames, i))
            else setHovered(i)
        },
        [frame, frames, seek]
    )
    // Picking a step (the ring, the map or the list) opens its evidence.
    const pick = useCallback(
        (i, { keepTab = false } = {}) => {
            if (frame !== null) seek(frameOfStep(frames, i))
            else setSelected(i)
            setFocusIndex(i)
            if (!keepTab) setTab((t) => (t === 'program' ? t : 'evidence'))
        },
        [frame, frames, seek]
    )
    const onRingKey = (e) => {
        const n = rings.steps.length
        const moves = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }
        let next = null
        if (e.key in moves) next = (focusIndex + moves[e.key] + n) % n
        else if (e.key === 'Home') next = 0
        else if (e.key === 'End') next = n - 1
        else if (e.key === 'Escape') {
            setSelected(null)
            setHovered(null)
            e.currentTarget.blur()
            return
        } else if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault()
            pick(focusIndex)
            return
        } else return
        e.preventDefault()
        setFocusIndex(next)
        onActive(next)
        stageRef.current?.querySelector(`[data-step="${next}"]`)?.focus()
    }

    // The tab and step go into the URL's fragment when the visitor picks them,
    // not on every frame of a replay.
    const viewTab = tab === 'program' && wide ? 'summary' : tab
    const urlStep = replaying ? null : selected
    useEffect(() => {
        if (!hashReady || playing) return
        const next = fragmentOf(viewTab, urlStep)
        if (next === window.location.hash || (!next && !window.location.hash)) return
        try {
            window.history.replaceState(window.history.state, '', `${window.location.pathname}${window.location.search}${next}`)
        } catch {
            // Some file:// contexts refuse it; the page still works.
        }
    }, [viewTab, urlStep, hashReady, playing])

    const emit = hostEmitter(onEvent)
    // A visitor's verify: the originals (mode 'verify' or 'restore'), or a changed copy.
    const verifyClick = (option, mode = 'verify') => {
        emit('verify_click', verifyClickProps(option, mode))
        verify(option)
    }

    const copyLink = async () => {
        try {
            await navigator.clipboard.writeText(`${copyHref}${fragmentOf(viewTab, urlStep)}`)
            setCopied(true)
            emit('share_copied', { kind: 'link' })
            setTimeout(() => setCopied(false), 2200)
        } catch {
            setCopied(false)
        }
    }

    const c = rings.counts
    const stats = [
        { ring: 'steps', big: `${c.stepsPassed}/${c.steps}`, small: rings.stoppedAt == null ? 'steps passed' : `steps, stopped at ${rings.stoppedAt + 1}` },
        { ring: 'checks', big: `${c.checksPassed}/${c.checks}`, small: c.checksFailed ? `screen checks, ${c.checksFailed} failed` : 'screen checks' },
        { ring: 'readbacks', big: `${c.readbacksPassed}/${c.readbacks}`, small: c.readbacksFailed ? `record checks, ${c.readbacksFailed} failed` : c.readbacksPassed ? 'record checks confirmed' : 'record checks, not reached' },
        { ring: 'identity', big: `${c.identityPassed}/${c.identity}`, small: 'right-record checks' },
    ]
    const when = startedAt ? runDate(startedAt) : null
    const kicker = hostKicker ?? (referral ? `Referral ${referral} of ${referrals}` : null)
    const tampered = Boolean(change)
    const verdict =
        phase === 'verify' || phase === 'build'
            ? null
            : result?.ok
              ? 'valid'
              : result?.reason === 'unsupported'
                ? 'unsupported'
                : result?.reason === 'not_loaded'
                  ? 'not_loaded'
                  : result
                    ? 'fails'
                    : null
    const witnessState = (present, w) => (!present ? null : !w ? 'pending' : w.ok ? 'pass' : 'fail')
    const witnesses = hasWitness
        ? { rekor: witnessState(files.anchor || files.receiptAnchor, witness?.rekor), tsa: witnessState(files.tsa, witness?.tsa) }
        : null
    const ariaSeal = `The receipt of this run: ${stats.map((l) => `${l.big} ${l.small}`).join('; ')}.`
    const busy = phase === 'verify' || phase === 'build'
    const lineStep = step
    const stepLine = lineStep
        ? `Step ${lineStep.i + 1} of ${rings.steps.length}${lineStep.section ? ` · ${lineStep.section}` : ''}${lineStep.t0 != null ? ` · at ${secs(lineStep.t0)}` : ''}`
        : null
    // The step the Evidence tab shows: the replay's, else the one picked.
    const evidenceIndex = replaying ? current.step : selected
    const evidenceStep = evidenceIndex != null ? rings.steps[evidenceIndex] : null
    const reached = rings.steps.filter((x) => x.status !== 'not_reached').length
    // The verdict in a few words, for the top bar: always in view.
    const chip =
        verdict === null
            ? { state: 'pending', text: phase === 'build' ? 'Assembling' : 'Checking signature' }
            : verdict === 'valid'
              ? { state: 'valid', text: tampered ? 'Restored · signature valid' : 'Signature valid' }
              : verdict === 'fails'
                ? { state: 'fails', text: tampered ? 'Changed copy fails' : 'Signature check fails' }
                : verdict === 'unsupported'
                  ? { state: 'unchecked', text: 'Report matches · signature not checked here' }
                  : { state: 'unchecked', text: 'Not checked here' }
    // Every tab is in the page; CSS hides "Program" from 900 px, where the map has its own pane.
    const allTabs = ['summary', 'program', 'steps', 'evidence', 'raw']
    const tabs = wide ? TABS : allTabs
    const onTabKey = (e) => {
        const i = tabs.indexOf(viewTab)
        const moves = { ArrowRight: 1, ArrowLeft: -1 }
        let next = null
        if (e.key in moves) next = tabs[(i + moves[e.key] + tabs.length) % tabs.length]
        else if (e.key === 'Home') next = tabs[0]
        else if (e.key === 'End') next = tabs[tabs.length - 1]
        else return
        e.preventDefault()
        setTab(next)
        e.currentTarget.querySelector(`[data-tab="${next}"]`)?.focus()
    }
    const appRef = useRef(null)
    // The top bar's height (it wraps on a phone), for the sticky tabs under it.
    const topRef = useRef(null)
    const pageRef = useRef(null)
    useEffect(() => {
        const top = topRef.current
        const root = pageRef.current
        if (!top || !root || typeof ResizeObserver === 'undefined') return undefined
        const ro = new ResizeObserver(() => root.style.setProperty('--top-h', `${top.offsetHeight}px`))
        ro.observe(top)
        return () => ro.disconnect()
    }, [])
    const onSplitKey = (e) => {
        const moves = { ArrowLeft: -2, ArrowRight: 2 }
        if (e.key in moves) saveSplit(split + moves[e.key])
        else if (e.key === 'Home') saveSplit(30)
        else if (e.key === 'End') saveSplit(70)
        else if (e.key === 'Enter') setExpanded((x) => !x)
        else return
        e.preventDefault()
    }
    const onSplitDown = (e) => {
        const box = appRef.current
        if (!box || e.button !== 0) return
        e.preventDefault()
        const el = e.currentTarget
        el.setPointerCapture?.(e.pointerId)
        const r = box.getBoundingClientRect()
        const move = (ev) => saveSplit(((ev.clientX - r.left) / r.width) * 100)
        const up = () => {
            el.removeEventListener('pointermove', move)
            el.removeEventListener('pointerup', up)
            el.removeEventListener('pointercancel', up)
        }
        el.addEventListener('pointermove', move)
        el.addEventListener('pointerup', up)
        el.addEventListener('pointercancel', up)
    }
    const showMap = wide || viewTab === 'program' || mapOpened

    // The signer line, always shown: who signed this receipt, or why it isn't verified.
    const signer = signerLine({ verdict, result, role: signerRole, label: signerLabel, demo: seal?.issuer === 'demo' })
    const hasRecord = Boolean(page.receiptRecord || files?.receipt || files?.receiptText || result?.record)
    const activeRecord = hasRecord && page.receiptRecord ? page.receiptRecord : seal
    const legacy = !hasRecord && typeof seal?.schema === 'string' && /^openadapt\.(local-seal|public-seal)\//.test(seal.schema)

    const verdictText =
        verdict === null ? (
            <span className={s.pending}>{phase === 'build' ? 'Assembling the receipt from the report' : 'Checking the Ed25519 signature in your browser'}</span>
        ) : verdict === 'valid' ? (
            <>
                <b>Valid.</b> This is the report exactly as the run wrote it, {trustWords}.
            </>
        ) : verdict === 'unsupported' ? (
            <>
                <b>The report matches.</b> This browser can&apos;t check Ed25519 signatures; {commands ? 'use the commands under Raw.' : 'check it from a terminal: openadapt verify RUN_FOLDER.'}
            </>
        ) : verdict === 'not_loaded' ? (
            <>
                <b>The files didn&apos;t load,</b> so nothing was checked here. {commands ? 'Use the commands under Raw.' : 'Check it from a terminal: openadapt verify RUN_FOLDER.'}
            </>
        ) : (
            <>
                <b>Fails.</b> {reasonText(result.reason)} <code className={s.code}>{result.reason}</code>
            </>
        )

    return (
        <>
            <a
                className={s.skip}
                href="#main"
                onClick={(e) => {
                    // Keep the fragment's tab and step: move focus, not the URL.
                    e.preventDefault()
                    document.getElementById('main')?.focus()
                }}
            >
                Skip to content
            </a>
            <div
                ref={pageRef}
                className={s.page}
                data-tone={tone}
                data-phase={phase}
                // With its own chrome the page sets the theme on <html> and inherits it,
                // so the server's HTML already has the visitor's theme; embedded, it sets its own.
                data-theme={chrome ? undefined : theme}
                data-layout={wide ? 'split' : 'stack'}
                data-expanded={wide && expanded ? '1' : undefined}
                data-view={viewTab}
                style={{ '--split': `${split}%` }}
            >
                <header className={s.top} ref={topRef}>
                    {links.home ? (
                        <Link href={links.home.href} className={s.home} aria-label={links.home.label}>
                            <OpenAdaptMark className={s.mark} />
                            <span>{links.home.label}</span>
                        </Link>
                    ) : (
                        <span className={s.home}>
                            <OpenAdaptMark className={s.mark} />
                            <span>OpenAdapt</span>
                        </span>
                    )}
                    <span className={s.crumb}>
                        <span>Signed run report</span>
                        {kicker ? <span>{kicker}</span> : null}
                    </span>
                    {runs?.length ? (
                        <nav className={s.runs} aria-label="The other runs">
                            {runs.map((r) => (
                                <Link
                                    key={r.sealId}
                                    href={r.href /* nosemgrep: react-href-var -- sealPagePath() builds /seals/ plus 16 hex digits of the Seal's SHA-256. */}
                                    className={s.run}
                                    data-tone={r.tone}
                                    aria-current={r.sealId === page.sealId ? 'page' : undefined}
                                    title={`Referral ${r.referral}: ${r.label}`}
                                >
                                    <span className={s.runSeal} aria-hidden="true">
                                        <SealArt rings={r.rings} tone={r.tone} digest={r.digest} variant="emblem" phase="rest" still label="" theme={theme} />
                                    </span>
                                    <span className={s.runText}>
                                        <b>{r.referral}</b>
                                        <span>{r.label}</span>
                                    </span>
                                </Link>
                            ))}
                        </nav>
                    ) : null}
                    <span className={s.topEnd}>
                        <span className={s.chip} data-chip={chip.state} role="status">
                            <span className={s.chipDot} aria-hidden="true" />
                            {chip.text}
                        </span>
                        {copyHref ? (
                            <button type="button" className={s.iconBtn} onClick={copyLink} title="Copy a link to this view" aria-label={copied ? 'Link copied' : 'Copy link'}>
                                <LinkIcon />
                                <span className={s.wideOnly}>{copied ? 'Copied' : 'Copy link'}</span>
                            </button>
                        ) : null}
                        <button
                            type="button"
                            className={s.iconBtn}
                            onClick={flipTheme}
                            aria-label={`Switch to the ${theme === 'dark' ? 'light' : 'dark'} theme`}
                            title={`Switch to the ${theme === 'dark' ? 'light' : 'dark'} theme`}
                        >
                            <ThemeIcon theme={theme} />
                        </button>
                    </span>
                </header>

                <main id="main" tabIndex={-1} className={s.app} ref={appRef} aria-labelledby="seal-h1">
                    <section className={s.hero} aria-labelledby="seal-h1">
                        <section className={s.stage} ref={stageRef} aria-label="The receipt" tabIndex={-1} onMouseLeave={() => setHovered(null)}>
                            <div className={s.tilt} ref={tiltRef}>
                                <SealArt
                                    rings={rings}
                                    tone={tone}
                                    digest={seed}
                                    phase={phase}
                                    buildMs={BUILD_MS}
                                    active={replaying ? null : shown}
                                    focusIndex={focusIndex}
                                    onActive={onActive}
                                    onPick={pick}
                                    onKey={onRingKey}
                                    ringFocus={ring}
                                    witnesses={witnesses}
                                    lit={lit}
                                    spot={current?.spotlight || null}
                                    label={ariaSeal}
                                    theme={theme}
                                />
                            </div>
                        </section>
                        <div className={s.heading}>
                            <h1 id="seal-h1" className={s.outcome}>
                                {label}
                            </h1>
                            {stopReason ? <p className={s.reason}>{cap(stopReason)}</p> : null}
                            <p className={s.meta}>
                                <span>{job}</span>
                                <span>{app}</span>
                                {when ? <span>{when}</span> : null}
                            </p>
                            <p className={s.verdict} data-verdict={verdict || 'pending'} aria-live="polite">
                                {verdictText}
                            </p>
                            <p className={s.signer} data-signer={signer.state} data-testid="receipt-signer">
                                <span>{signer.text}</span>
                            </p>
                            {tampered && verdict === 'fails' ? (
                                <div className={s.changed} data-changed="" data-testid="receipt-demo">
                                    <p className={s.changeHead}>
                                        <b>This changed copy fails:</b> {change.field === 'model_calls' ? 'model calls' : 'outcome'} {change.from} → {change.to}. The receipt no longer matches.
                                    </p>
                                    <p className={s.change}>
                                        Changed in a copy of the {change.target === 'seal' ? 'receipt' : 'report'}: <code>{change.field}</code>{' '}
                                        <del>{change.from}</del> → <ins>{change.to}</ins>.
                                    </p>
                                    <p className={s.change}>{unchanged}</p>
                                    <div className={s.actions}>
                                        <button type="button" className={s.primary} onClick={() => verifyClick(null, 'restore')} disabled={busy}>
                                            Restore
                                        </button>
                                        <button type="button" className={s.ghost} aria-expanded={anotherOpen} aria-controls="receipt-changes" onClick={() => setAnotherOpen((o) => !o)}>
                                            Try another change
                                        </button>
                                    </div>
                                    <div id="receipt-changes" className={s.another} role="group" aria-label="Other changes" hidden={!anotherOpen}>
                                        {tamper
                                            .filter((t) => t.id !== change.id)
                                            .map((t) => (
                                                <button key={t.id} type="button" className={s.tchip} disabled={busy} onClick={() => verifyClick(t)}>
                                                    <span>{t.label}</span>
                                                    <code>
                                                        {t.from} → {t.to}
                                                    </code>
                                                </button>
                                            ))}
                                    </div>
                                </div>
                            ) : null}
                            <div className={s.actions}>
                                <button type="button" className={s.primary} onClick={playing ? () => setPlaying(false) : play} disabled={busy}>
                                    <span aria-hidden="true">{playing ? '❚❚' : '▶'}</span>
                                    {playing ? 'Pause the run' : replaying ? 'Resume the run' : 'Play the run'}
                                </button>
                                <button type="button" className={s.ghost} onClick={() => verifyClick(null, tampered ? 'restore' : 'verify')} disabled={busy}>
                                    Verify
                                </button>
                                {tampered && verdict === 'fails' ? null : (
                                    <button
                                        type="button"
                                        className={s.ghost}
                                        onClick={() => {
                                            setAnotherOpen(false)
                                            verifyClick(tamper[0])
                                        }}
                                        disabled={busy || !tamper.length}
                                    >
                                        Try changing it
                                    </button>
                                )}
                            </div>
                        </div>
                        <div className={s.dock}>
                            <Player
                                frames={frames}
                                frame={frame}
                                playing={playing}
                                speed={speed}
                                busy={busy}
                                rings={rings}
                                onPlay={play}
                                onPause={() => setPlaying(false)}
                                onSeek={seek}
                                onNext={toNextHighlight}
                                onSpeed={setSpeed}
                                onClose={stopReplay}
                            />
                            <p className={s.stepLine} data-step={step ? step.i : ''} aria-live="polite">
                                {stepLine ||
                                    (verdict === 'valid'
                                        ? `✓ Signature valid over this exact report · ${reached} steps`
                                        : verdict === 'fails'
                                          ? `✗ ${reasonText(result?.reason)}`
                                          : ' ')}
                            </p>
                        </div>
                    </section>

                    <section
                        className={s.mapPane}
                        aria-labelledby="map-h"
                        id="seal-panel-program"
                        role={wide ? undefined : 'tabpanel'}
                    >
                        <div className={s.paneHead}>
                            <h2 id="map-h">Program steps for this run</h2>
                            {wide ? (
                                <button type="button" className={s.iconBtn} aria-pressed={expanded} onClick={() => setExpanded((x) => !x)}>
                                    {expanded ? 'Show details' : 'Expand map'}
                                </button>
                            ) : null}
                        </div>
                        {showMap ? (
                            <SealMap
                                program={program}
                                map={{ title: `${job} · ${app}`, ...map }}
                                step={shown}
                                status={step ? (step.status === 'stopped' ? 'stopped' : current?.stage === 'done' ? 'saved' : 'running') : null}
                                onPick={(i) => pick(i)}
                                anchor={rings.anchor}
                                sealRun={{ rings, tone, irisSeed: seed, referral }}
                                sealLine={sealOutcomeLine({ rings, label, stopReason }, verdict === 'valid')}
                                theme={theme}
                                fill={wide}
                            />
                        ) : null}
                    </section>

                    <div
                        className={s.resizer}
                        role="separator"
                        aria-orientation="vertical"
                        aria-label="Resize the program map"
                        aria-valuenow={split}
                        aria-valuemin={30}
                        aria-valuemax={70}
                        tabIndex={0}
                        onKeyDown={onSplitKey}
                        onPointerDown={onSplitDown}
                        onDoubleClick={() => saveSplit(50)}
                        title="Drag, or use the arrow keys. Enter expands the map."
                    />

                    <div className={s.tabs} role="tablist" aria-label="Details" onKeyDown={onTabKey}>
                        {allTabs.map((t) => (
                            <button
                                key={t}
                                type="button"
                                role="tab"
                                id={`seal-tab-${t}`}
                                data-tab={t}
                                aria-selected={viewTab === t}
                                aria-controls={`seal-panel-${t}`}
                                tabIndex={viewTab === t ? 0 : -1}
                                onClick={() => setTab(t)}
                            >
                                {TAB_LABELS[t]}
                                {t === 'steps' ? <span className={s.count}>{rings.steps.length}</span> : null}
                                {t === 'evidence' && evidenceStep ? <span className={s.count}>{evidenceStep.i + 1}</span> : null}
                            </button>
                        ))}
                    </div>

                    <div className={s.panels}>
                        <section id="seal-panel-summary" role="tabpanel" aria-labelledby="seal-tab-summary" hidden={viewTab !== 'summary'} className={s.panel}>
                            <p className={s.line}>{line}</p>
                            {authorization && authorizedLine ? (
                                <p className={s.by}>
                                    <a href={`https://github.com/${authorization.login}`} rel="noopener noreferrer">
                                        {authorizedLine}
                                    </a>
                                </p>
                            ) : null}
                            <dl className={s.stats} aria-label="What the receipt shows">
                                {stats.map((l) => (
                                    <div key={l.ring} data-ring={l.ring} onMouseEnter={() => setRing(l.ring)} onMouseLeave={() => setRing(null)}>
                                        <dt>
                                            <span className={s.swatch} aria-hidden="true" />
                                            {l.small}
                                        </dt>
                                        <dd>{l.big}</dd>
                                    </div>
                                ))}
                            </dl>
                            <p className={s.calls}>
                                {c.modelCalls == null
                                    ? `The program ran for ${secs(rings.runMs)}.`
                                    : `The program ran for ${secs(rings.runMs)} and made ${c.modelCalls} AI model calls.`}
                            </p>

                            {page.jobSummary && verdict !== 'fails' ? (
                                <section aria-labelledby="seal-job" data-testid="receipt-job">
                                    <h2 id="seal-job" className={s.sub}>
                                        Job and worker
                                    </h2>
                                    <dl className={s.job}>
                                        {page.jobSummary.map((row) => (
                                            <div key={row.label}>
                                                <dt>{row.label}</dt>
                                                <dd title={row.title}>{row.value}</dd>
                                            </div>
                                        ))}
                                    </dl>
                                    <p className={s.line}>The machine that signed the receipt named the job and the worker. Receipts for the same job share its fingerprint, whoever does the work.</p>
                                </section>
                            ) : null}

                            <h2 className={s.sub}>The signature check</h2>
                            <div className={s.proof}>
                                <HashLine
                                    label={tampered && change.target === 'report' ? 'This copy of report.json' : 'report.json, in this browser'}
                                    from={activeRecord.signature}
                                    to={digest}
                                    against={activeRecord.subject_sha256}
                                    running={phase === 'verify'}
                                    still={reduced}
                                />
                                <div className={s.signed}>
                                    <span className={s.proofLabel}>Signed in the receipt</span>
                                    <code className={s.hex}>{activeRecord.subject_sha256}</code>
                                </div>
                            </div>

                            <p className={s.foot}>
                                {footer || "The signature comes from the machine that ran it: it shows the report hasn't changed since the run."}{' '}
                                {links.programMap ? <Link href={links.programMap.href}>{links.programMap.label}</Link> : null}{' '}
                                <a href={links.docs || 'https://docs.openadapt.ai/reference/receipts-and-seals/'}>How receipts work</a>
                            </p>
                        </section>

                        <section id="seal-panel-steps" role="tabpanel" aria-labelledby="seal-tab-steps" hidden={viewTab !== 'steps'} className={s.panel}>
                            <StepList rings={rings} active={evidenceIndex} onPick={(i) => pick(i)} onFocusStep={(i) => pick(i, { keepTab: true })} />
                        </section>

                        <section id="seal-panel-evidence" role="tabpanel" aria-labelledby="seal-tab-evidence" hidden={viewTab !== 'evidence'} className={s.panel}>
                            {evidenceStep ? (
                                <>
                                    <div className={s.evHead}>
                                        <p className={s.evTitle}>
                                            <span className={s.evNum}>Step {evidenceStep.i + 1} of {rings.steps.length}</span>
                                            {evidenceStep.section ? <span>{evidenceStep.section}</span> : null}
                                            {evidenceStep.t0 != null ? <span>at {secs(evidenceStep.t0)}</span> : null}
                                        </p>
                                        <span className={s.evNav}>
                                            <button type="button" className={s.iconBtn} onClick={() => (replaying ? stepBy(-1) : pick(Math.max(0, evidenceStep.i - 1)))} disabled={evidenceStep.i === 0} aria-label="Previous step" title="Previous step (k)">
                                                ‹
                                            </button>
                                            <button type="button" className={s.iconBtn} onClick={() => (replaying ? stepBy(1) : pick(Math.min(rings.steps.length - 1, evidenceStep.i + 1)))} disabled={evidenceStep.i === rings.steps.length - 1} aria-label="Next step" title="Next step (j)">
                                                ›
                                            </button>
                                        </span>
                                    </div>
                                    <StepPanel
                                        step={evidenceStep}
                                        rings={rings}
                                        media={media[evidenceStep.i]}
                                        frame={current}
                                        stopReason={stopReason}
                                        stopNote={stopNote}
                                        mediaNote={mediaNote}
                                    />
                                </>
                            ) : (
                                <div className={s.empty}>
                                    <p>Pick a step on the map, on the receipt or in Steps to see its checks{media.some((m) => m && (m.crop || m.frame)) ? ', its pictures' : ''} and its record checks.</p>
                                    {rings.anchor ? (
                                        <button type="button" className={s.ghost} onClick={() => pick(rings.anchor.step)}>
                                            Show the step the receipt certifies (step {rings.anchor.step + 1})
                                        </button>
                                    ) : null}
                                </div>
                            )}
                        </section>

                        <section id="seal-panel-raw" role="tabpanel" aria-labelledby="seal-tab-raw" hidden={viewTab !== 'raw'} className={s.panel}>
                            {legacy ? (
                                <p className={s.older} data-format="">
                                    Format: {seal.schema.replace(/^openadapt\./, '')}, still verifies
                                </p>
                            ) : hasRecord ? (
                                <p className={s.older} data-format="">
                                    Format: record/run/v1
                                </p>
                            ) : null}
                            <RecordTable seal={activeRecord} isRecord={hasRecord} files={files} links={links} witnesses={witnesses} witness={witness} live={change ? null : live} authorization={authorization} authorizedLine={authorizedLine} />
                            {commands ? (
                                <>
                                    <h2 className={s.sub}>{page.commandsLabel || 'Check the same files on your computer'}</h2>
                                    {/* Focusable, so the keyboard can scroll it. */}
                                    <pre className={s.cmds} tabIndex={0}>
                                        <code>{commands}</code>
                                    </pre>
                                </>
                            ) : null}
                        </section>
                    </div>
                </main>
            </div>
        </>
    )
}

function LinkIcon() {
    return (
        <svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true">
            <path d="M10 14a4.5 4.5 0 0 0 6.4 0l3-3a4.5 4.5 0 0 0-6.4-6.4l-1 1M14 10a4.5 4.5 0 0 0-6.4 0l-3 3a4.5 4.5 0 0 0 6.4 6.4l1-1" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
        </svg>
    )
}

function ThemeIcon({ theme }) {
    return theme === 'dark' ? (
        <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
            <circle cx="12" cy="12" r="4.2" fill="none" stroke="currentColor" strokeWidth="1.8" />
            <path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2M5.3 5.3l1.6 1.6M17.1 17.1l1.6 1.6M5.3 18.7l1.6-1.6M17.1 6.9l1.6-1.6" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
        </svg>
    ) : (
        <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
            <path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5Z" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinejoin="round" />
        </svg>
    )
}
