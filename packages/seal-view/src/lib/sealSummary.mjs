// What a Seal page says about one run in words: its tone, its label, one line,
// and a plain reason for a stop. Read from the run's Seal, its report and the
// rings (./sealRings.mjs) only: outcomes, counts and the engine's halt text,
// never a recorded value. openadapt.ai's card wording (data/site/sealChecks.mjs
// cardFor) and stop reasons (lib/receiptSummary.mjs stopReason), unchanged.

// What a VERIFIED receipt checked, by its evidence scope's basis (#2856). A
// screen check or a reopen is not a read of the record store.
const BASIS_CARDS = {
    post_save_screen: ['Saved and checked on screen', 'After the save, the form closed with no error and every value was on the screen.'],
    reopened_record: ['Saved and checked on screen', 'Reopened after the save, the record showed every value.'],
    separate_session: ['Saved and checked', 'A separate session read every value back.'],
    fresh_reload: ['Saved and checked', 'A fresh reload read every value back.'],
}

/** The card for a run, from its Seal's outcome, the report's transaction
 * outcome and, for a receipt, its evidence scope ({ basis, word }). */
export function cardFor(outcome, transaction, { readBack = false, scope = null } = {}) {
    if (outcome === 'UNKNOWN' && scope?.word === 'SHOWN') {
        // The older word: never VERIFIED, and the record was not read back.
        return {
            tone: 'halt',
            label: 'Shown on screen (older format)',
            line: 'An older receipt: the screen was read again after the save, not the record.',
        }
    }
    const byBasis = outcome === 'VERIFIED' && BASIS_CARDS[scope?.basis]
    if (byBasis) return { tone: 'ok', label: byBasis[0], line: byBasis[1] }
    if (outcome === 'VERIFIED' && readBack) {
        return {
            tone: 'ok',
            label: 'Saved and checked',
            line: 'The entry reached the record, and reading the record back found it there.',
        }
    }
    if (outcome === 'VERIFIED') {
        return {
            tone: 'ok',
            label: 'Completed',
            line: "Every step's checks passed. This run didn't read the saved record back.",
        }
    }
    if (transaction === 'SAVED_AWAITING_CHECK') {
        // Sent, not settled: never shown as saved and checked.
        return {
            tone: 'halt',
            label: 'Awaiting counterparty confirmation',
            line: 'The entry was sent. The other party has not confirmed it yet; a signed update records the answer.',
        }
    }
    if (transaction === 'HALTED_BEFORE_EFFECT') {
        return {
            tone: 'halt',
            label: 'Stopped before saving',
            line: 'The run stopped before it changed anything, so a person decides what happens next.',
        }
    }
    if (transaction === 'RECONCILIATION_REQUIRED') {
        return {
            tone: 'halt',
            label: 'Stopped for a person to check',
            line: "The run stopped after a save it couldn't confirm, so a person checks the record before anything else runs.",
        }
    }
    return {
        tone: 'halt',
        label: 'Stopped',
        line: 'The run stopped, so a person decides what happens next.',
    }
}

// A plain reason for a stop, from the engine's halt text. Unknown stops keep
// the outcome's own wording.
const STOP_REASONS = [
    [/duplicate|already exists|1 of 1|existing (?:chart|record|patient)|No matches were found/i, 'possible duplicate patient'],
    [/0 records match|never reached the record|missing \/ phantom/i, 'the save never reached the record'],
    [/identity|wrong (?:record|patient)/i, "couldn't confirm the right record"],
]

// What the replay says at the stop, for each plain reason.
const STOP_NOTES = {
    'possible duplicate patient':
        'The screen check before saving expected the app to find no matching patient. It found one, so the run stopped before it changed anything.',
    'the save never reached the record':
        "The app showed its saved message, but reading the record back found nothing there, so the run stopped instead of reporting success.",
    "couldn't confirm the right record":
        "The run couldn't confirm it was on the right record, so it stopped before acting.",
}

export function stopReason(report) {
    const text = [report?.halt?.reason, report?.halt?.intent].filter(Boolean).join(' ')
    const hit = STOP_REASONS.find(([re]) => re.test(text))
    return hit ? hit[1] : null
}

// What did the work, in words, for each worker kind a receipt can name.
const WORKERS = {
    compiled_replay: 'A compiled program',
    local_vlm: 'A vision model running locally',
    external_agent: 'An outside AI agent',
    api: 'A direct API call',
    human: 'A person',
    read_only_reconciler: 'A checker that only reads records',
}

/** The job and worker a receipt names, as { label, value, title? } rows; null
 * when it names none, or names a worker this page doesn't know. */
export function jobSummary(binding) {
    if (!binding || !Object.hasOwn(WORKERS, binding.worker_kind)) return null
    const digest = String(binding.job_digest)
    return [
        { label: 'Worker', value: WORKERS[binding.worker_kind] },
        { label: 'Work item', value: String(binding.obligation_id) },
        { label: 'Attempt', value: String(binding.attempt_id) },
        { label: 'Job fingerprint', value: digest.replace(/^sha256:/, '').slice(0, 12), title: digest },
    ]
}

/** jobSummary's rows for a check's result, read only from the statement whose
 * signature verified. Null while a check runs and after one that failed or
 * couldn't run: `ok` covers the whole check (the report and any log entry
 * too), and `record.ok` the receipt's own signature. */
export const verifiedJobSummary = (result) =>
    result?.ok === true && result.record?.ok === true ? jobSummary(result.record.statement?.predicate?.job_binding) : null

/** { tone, label, line, headline, reason, note } for one run. */
export function sealSummary(report, seal, rings) {
    const card = cardFor(seal?.outcome, report?.transaction_outcome, {
        readBack: Boolean(rings?.counts?.readbacksPassed),
        scope: seal?.evidence_scope,
    })
    const reason = seal?.outcome === 'VERIFIED' ? null : stopReason(report)
    return {
        ...card,
        headline: reason ? `${card.label}: ${reason}` : card.label,
        reason,
        note: reason ? STOP_NOTES[reason] || null : null,
    }
}
