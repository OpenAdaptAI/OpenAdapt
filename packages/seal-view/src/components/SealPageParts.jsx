// The Seal page's parts below its hero (./SealPage.jsx): the step list, the
// replay player, the selected step's evidence and the record table.
import { useEffect, useRef, useState } from 'react'
import { rekorSearchUrl } from '../lib/rekorLive.mjs'
import { safeHref } from '../lib/safeFileHref.mjs'
import { recordChecksLine } from '../lib/recordChecks.mjs'
import { verifiedJobSummary } from '../lib/sealSummary.mjs'
import s from './SealPage.module.css'

const SPEEDS = [1, 2, 4]
const secs = (ms) => `${(ms / 1000).toFixed(1)} s`

// The job and worker the receipt names, once its check has passed. `result` is
// the page's check result; null, failed or unavailable draws nothing.
export function ReceiptJob({ result }) {
    const rows = verifiedJobSummary(result)
    if (!rows) return null
    return (
        <section aria-labelledby="seal-job" data-testid="receipt-job">
            <h2 id="seal-job" className={s.sub}>
                Job and worker
            </h2>
            <dl className={s.job}>
                {rows.map((row) => (
                    <div key={row.label}>
                        <dt>{row.label}</dt>
                        <dd title={row.title}>{row.value}</dd>
                    </div>
                ))}
            </dl>
            <p className={s.line}>The machine that signed the receipt named the job and the worker. Receipts for the same job share its fingerprint, whoever does the work.</p>
        </section>
    )
}

// Every step in one list: its number, name, section, result and checks. One
// row is in the tab order; the arrow keys move between rows and show each
// row's evidence when Enter or a click picks it.
export function StepList({ rings, active, onPick, onFocusStep }) {
    const list = useRef(null)
    const [focus, setFocus] = useState(active ?? 0)
    useEffect(() => {
        if (active != null) setFocus(active)
    }, [active])
    const n = rings.steps.length
    const onKey = (e) => {
        const moves = { ArrowDown: 1, ArrowUp: -1 }
        let next = null
        if (e.key in moves) next = Math.max(0, Math.min(n - 1, focus + moves[e.key]))
        else if (e.key === 'Home') next = 0
        else if (e.key === 'End') next = n - 1
        else return
        e.preventDefault()
        setFocus(next)
        onFocusStep(next)
        list.current?.querySelector(`[data-row="${next}"]`)?.focus()
    }
    return (
        <ol className={s.steps} ref={list} data-steplist="" onKeyDown={onKey} aria-label="The run's steps">
            {rings.steps.map((st) => {
                const petal = rings.identity.find((p) => p.step === st.i)
                const reads = rings.readbacks.filter((r) => r.step === st.i)
                const checks = st.checks.passed + st.checks.failed
                return (
                    <li key={st.i}>
                        <button
                            type="button"
                            data-row={st.i}
                            data-status={st.status}
                            aria-current={active === st.i ? 'step' : undefined}
                            tabIndex={focus === st.i ? 0 : -1}
                            onClick={() => onPick(st.i)}
                        >
                            <span className={s.sNum}>{String(st.i + 1).padStart(2, '0')}</span>
                            <span className={s.sMark} aria-hidden="true">
                                {st.status === 'passed' ? '✓' : st.status === 'stopped' ? '■' : '·'}
                            </span>
                            <span className={s.sName}>
                                {st.name}
                                {st.section ? <small>{st.section}</small> : null}
                            </span>
                            <span className={s.sTags}>
                                {petal ? <span data-ok={petal.result === 'passed' ? '1' : '0'}>record</span> : null}
                                {checks ? <span data-ok={st.checks.failed ? '0' : '1'}>{checks} {checks === 1 ? 'check' : 'checks'}</span> : null}
                                {reads.length ? <span data-ok={reads.some((r) => r.result === 'failed') ? '0' : '1'}>{reads.length} record {reads.length === 1 ? 'check' : 'checks'}</span> : null}
                            </span>
                            <span className={s.srOnly}>
                                {st.status === 'passed' ? ', passed' : st.status === 'stopped' ? ', stopped here' : ', not reached'}
                                {petal ? ', checks the right record' : ''}
                            </span>
                        </button>
                    </li>
                )
            })}
        </ol>
    )
}

// Play, pause, the next highlight, speed and a scrubber, all over the one frame index.
export function Player({ frames, frame, playing, speed, busy, rings, onPlay, onPause, onSeek, onNext, onSpeed, onClose }) {
    const at = frame ?? 0
    const f = frames[at]
    const t = f ? rings.steps[f.step]?.t0 ?? 0 : 0
    return (
        <div className={s.player} data-active={frame !== null ? '1' : undefined}>
            <button type="button" className={s.pBtn} onClick={playing ? onPause : onPlay} disabled={busy} aria-label={playing ? 'Pause' : 'Play the run'}>
                {playing ? '❚❚' : '▶'}
            </button>
            <button type="button" className={s.pBtn} onClick={onNext} disabled={busy} aria-label="Next highlight" title="Next highlight (Shift + →)">
                ⏭
            </button>
            <input
                className={s.scrub}
                type="range"
                min="0"
                max={frames.length - 1}
                value={at}
                disabled={busy}
                aria-label="Position in the run"
                aria-valuetext={f ? `Step ${f.step + 1} of ${rings.steps.length}` : undefined}
                onChange={(e) => onSeek(Number(e.target.value))}
            />
            <span className={s.pTime}>
                {secs(t)} / {secs(rings.runMs)}
            </span>
            <span className={s.speeds} role="group" aria-label="Speed">
                {SPEEDS.map((x) => (
                    <button key={x} type="button" aria-pressed={speed === x} onClick={() => onSpeed(x)}>
                        {x}×
                    </button>
                ))}
            </span>
            {frame !== null ? (
                <button type="button" className={s.pBtn} onClick={onClose} aria-label="Leave the replay">
                    ×
                </button>
            ) : null}
        </div>
    )
}

// The step being shown, as a compact table, with its read-backs and pictures.
export function StepPanel({ step, rings, media, frame, stopReason, stopNote, mediaNote }) {
    const reads = rings.readbacks.filter((r) => r.step === step.i)
    const petal = rings.identity.find((p) => p.step === step.i)
    const n = step.checks.passed + step.checks.failed
    const replay = Boolean(frame)
    const shownReads = replay ? (frame.step === step.i ? frame.readbacks : 0) : reads.length
    const spot = replay ? frame.spotlight : null
    const rows = [
        ['Action', step.name],
        [
            'Result',
            step.status === 'passed' ? '✓ Passed' : step.status === 'stopped' ? `■ Stopped here${stopReason ? `: ${stopReason}` : ''}` : 'Not reached',
            step.status === 'passed' ? 'ok' : step.status === 'stopped' ? 'halt' : 'ghost',
            'stop',
        ],
        petal
            ? ['Right record', petal.result === 'passed' ? '✓ Confirmed before acting' : petal.result === 'not_reached' ? 'Not reached' : '✗ Not confirmed', petal.result === 'passed' ? 'ok' : 'ghost', 'identity']
            : null,
        n ? ['Screen checks', step.checks.failed ? `■ ${step.checks.failed} of ${n} failed` : `✓ ${step.checks.passed} of ${n} passed`, step.checks.failed ? 'halt' : 'ok', 'checks'] : null,
        reads.length
            ? [
                  'Read-back',
                  recordChecksLine(reads.filter((r) => r.result === 'passed').length, reads.length),
                  reads.some((r) => r.result === 'failed') ? 'halt' : reads.every((r) => r.result === 'passed') ? 'ok' : 'ghost',
                  'save',
              ]
            : null,
    ].filter(Boolean)
    return (
        <aside className={s.inspector} role="region" aria-label="The selected step" data-status={step.status} data-step={step.i} data-spot={spot || undefined} aria-live="polite">
            <div className={s.inMain}>
                <table className={s.kv}>
                    <tbody>
                        {rows.map(([k, v, tone, key]) => (
                            <tr key={k} data-tone={tone} data-spot={spot && spot === key ? '1' : undefined}>
                                <th scope="row">{k}</th>
                                <td>{v}</td>
                            </tr>
                        ))}
                    </tbody>
                </table>
                {spot === 'stop' && stopNote ? <p className={s.spotNote}>{stopNote}</p> : null}
                {media && (media.crop || media.frame) ? (
                <div className={s.shots}>
                    {media.crop ? (
                        <figure>
                            {/* eslint-disable-next-line @next/next/no-img-element */}
                            <img src={media.crop} alt="The step's target as recorded, synthetic data" width="160" height="64" loading="lazy" />
                            <figcaption>Recorded</figcaption>
                        </figure>
                    ) : null}
                    {media.frame ? (
                        <figure>
                            {/* eslint-disable-next-line @next/next/no-img-element */}
                            <img src={media.frame} alt="The screen after this step in this run, synthetic data" width="640" height="400" loading="lazy" />
                            <figcaption>This run</figcaption>
                        </figure>
                    ) : null}
                    {mediaNote ? <p className={s.shotsNote} data-media-note="">{mediaNote}</p> : null}
                </div>
            ) : null}
            </div>
            {reads.length ? (
                    <table className={s.readTable} data-count={shownReads}>
                        <caption>Each saved field was read back from the record after the save. The values aren&apos;t published.</caption>
                        <thead>
                            <tr>
                                <th scope="col">Field</th>
                                <th scope="col">Expected</th>
                                <th scope="col">Read back</th>
                                <th scope="col" aria-label="Result" />
                            </tr>
                        </thead>
                        <tbody>
                            {reads.map((r, k) => {
                                const done = k < shownReads && r.result !== 'not_reached'
                                const record = /record exists/i.test(r.label || '')
                                return (
                                    <tr key={r.i} data-done={done ? '1' : '0'} data-result={done ? r.result : undefined} data-new={replay && k === shownReads - 1 ? '1' : undefined}>
                                        <td>{record ? 'The new record' : (r.label || `Read ${k + 1}`).replace(/ matches$/, '')}</td>
                                        <td>{record ? 'exactly 1' : 'as entered'}</td>
                                        <td>{done ? (r.result === 'passed' ? (record ? '1 found' : 'equal') : record ? 'not exactly 1' : 'not equal') : '…'}</td>
                                        <td>{done ? (r.result === 'passed' ? '✓' : '✗') : ''}</td>
                                    </tr>
                                )
                            })}
                        </tbody>
                    </table>
                ) : null}
        </aside>
    )
}

const utc = (seconds) => new Date(seconds * 1000).toISOString().replace('T', ' ').replace(/\.\d+Z$/, ' UTC')
const isoUtc = (iso) => String(iso).replace('T', ' ').replace(/(\.\d+)?Z$/, ' UTC')
const short = (hex, n = 16) => `${String(hex).slice(0, n)}…`
const WITNESS_REASONS = {
    anchor_mismatch: "The log entry isn't for this receipt.",
    anchor_key_mismatch: "The log entry isn't signed by the receipt's key.",
    anchor_bad_signature: "The log entry's signature doesn't match.",
    anchor_unknown_log: "The entry names a log this site doesn't pin.",
    anchor_bad_timestamp: "The log's signed timestamp doesn't verify.",
    anchor_bad_inclusion: "The inclusion proof doesn't reach the log's tree.",
    anchor_bad_checkpoint: "The log's signed checkpoint doesn't verify.",
    anchor_malformed: "The log entry isn't well formed.",
    tsa_imprint_mismatch: "The timestamp stamps a different digest from this receipt's.",
    tsa_bad_signature: "The timestamp's signature doesn't verify.",
    tsa_untrusted: "The timestamp doesn't chain to the pinned Sigstore root.",
    tsa_expired: "The timestamp's certificate wasn't valid at that time.",
    tsa_not_timestamping: "The signing certificate isn't for time stamping.",
    tsa_content_mismatch: "The timestamp's signed content doesn't match.",
    tsa_malformed: "The timestamp isn't well formed.",
    tsa_token_missing: "The timestamp's token file is missing.",
    tsa_token_mismatch: "The timestamp's token file isn't the one its record names.",
}

// The signed fields and the outside witnesses, one table. A witness the files
// don't have has no row.
export function RecordTable({ seal, isRecord = false, files, links, witnesses, witness, live, authorization, authorizedLine }) {
    const r = witness?.rekor
    const t = witness?.tsa
    const rows = [
        ['Outcome', <code key="o">{seal.outcome}</code>, null],
        ['Report SHA-256', <code key="d" title={seal.subject_sha256}>{short(seal.subject_sha256, 24)}</code>, null],
        ['Signed by', <code key="k">{seal.key_id}</code>, null],
        ['Signature', <code key="s" title={seal.signature}>{short(seal.signature, 24)}</code>, 'Ed25519'],
        ...(isRecord
            ? [
                  ...(seal.started_hour ? [['Started', isoUtc(seal.started_hour), null]] : []),
                  ...(seal.program_id ? [['Program', <code key="pr">{seal.program_id}</code>, null]] : []),
              ]
            : [
                  ['Issued', isoUtc(seal.issued_at), null],
                  ...(seal.scope_item ? [['Scope', <code key="sc">{seal.scope_item}</code>, null]] : []),
              ]),
    ]
    if (witnesses?.rekor) {
        rows.push([
            'Public log',
            witnesses.rekor === 'pending' ? (
                'Checking…'
            ) : r?.ok ? (
                <span key="r">
                    Sigstore Rekor entry{' '}
                    <a href={rekorSearchUrl(r.logIndex)} rel="noopener noreferrer">
                        {r.logIndex}
                    </a>
                    , logged {utc(r.integratedTime)}, log <code>{short(r.logId, 8)}</code>. The inclusion proof, signed timestamp and
                    checkpoint verify against the pinned Rekor key.
                    {live === 'match' ? ' This entry matches the public log.' : live === 'differs' ? ' The public log serves a different entry.' : ''}
                </span>
            ) : (
                <span key="rf">
                    {WITNESS_REASONS[r?.reason] || "The log entry doesn't verify."} <code>{r?.reason}</code>
                </span>
            ),
            witnesses.rekor,
        ])
    }
    if (witnesses?.tsa) {
        rows.push([
            'Timestamp',
            witnesses.tsa === 'pending' ? (
                'Checking…'
            ) : t?.ok ? (
                <span key="t">
                    Sigstore Timestamp Authority (RFC 3161): {isoUtc(t.genTime)}, over this receipt&apos;s SHA-256, chained to the pinned{' '}
                    <a href="https://timestamp.sigstore.dev/api/v1/timestamp/certchain" rel="noopener noreferrer">
                        Sigstore TSA root
                    </a>
                    .
                </span>
            ) : (
                <span key="tf">
                    {WITNESS_REASONS[t?.reason] || "The timestamp doesn't verify."} <code>{t?.reason}</code>
                </span>
            ),
            witnesses.tsa,
        ])
    }
    if (authorization && authorizedLine) {
        rows.push([
            'Authorized',
            <span key="a">
                {authorizedLine}, with an SSH key{' '}
                <a href={`https://github.com/${authorization.login}.keys`} rel="noopener noreferrer">
                    GitHub lists for @{authorization.login}
                </a>
                .
            </span>,
            'pass',
        ])
    }
    return (
        <section className={s.record} aria-labelledby="record-h">
            <h2 id="record-h" className={s.recordH}>
                The signed record
            </h2>
            <table className={s.recordTable}>
                <tbody>
                    {rows.map(([k, v, state]) => (
                        <tr key={k} data-state={state || undefined}>
                            <th scope="row">
                                {state === 'pass' || state === 'fail' || state === 'pending' ? <span className={s.wMark} aria-hidden="true" /> : null}
                                {k}
                            </th>
                            <td>{v}</td>
                        </tr>
                    ))}
                </tbody>
            </table>
            {links.file ? (
                <p className={s.fileLinks}>
                    {[
                        'report.json',
                        files.receipt ? 'receipt.json' : null,
                        files.receiptAnchor ? 'receipt.anchor.json' : null,
                        files.seal ? 'seal.json' : null,
                        files.anchor ? 'seal.anchor.json' : null,
                        files.tsa ? 'seal.tsa.json' : null,
                        files.tsr ? 'seal.tsr' : null,
                    ]
                        .filter(Boolean)
                        .map((name) => [name, safeHref(links.file(name))])
                        .filter(([, href]) => href)
                        .map(([name, href]) => (
                            <a key={name} href={href}>
                                {name}
                            </a>
                        ))}
                    {links.keys && safeHref(links.keys.href) ? <a href={safeHref(links.keys.href) /* nosemgrep: react-href-var -- safeHref allows only a relative path or an https URL. */}>{links.keys.label}</a> : null}
                </p>
            ) : null}
        </section>
    )
}
