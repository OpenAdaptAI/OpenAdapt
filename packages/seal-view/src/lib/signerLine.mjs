// The receipt page's signer line: who signed this receipt, or why it isn't
// verified. Never "Signed by" before the check passes, nor when the key is
// unknown or revoked, or the receipt or the report was changed (the older
// seal's check stops at the report's digest before it reaches the key).
//
// verdict: null (checking), 'valid', 'fails', or another value (not checked here).
// result: the check's result; result.record is the record/run/v1 receipt's.
// role: 'this_computer' only when the host checked against this computer's
//   own key, or 'demo'. label: the host's exact words for a verified signer
//   (e.g. a website naming the computer that ran it), used instead of the
//   default ones. demo: the older seal says it was issued by a demo key.
// Returns { state, text }; state is pending, signed, demo, unknown, fails or unchecked.

const THIS_COMPUTER = 'Signed by this computer'
const UNKNOWN_SIGNER = new Set(['unknown_key', 'key_mismatch', 'ambiguous_key'])
const REFUSALS = {
    revoked_key: 'Not verified: the signing key was revoked',
    bad_signature: 'Not verified: the receipt was changed after it was signed',
    malformed: 'Not verified: malformed receipt',
    subject_mismatch: "Not verified: the report doesn't match the receipt",
}

export function signerLine({ verdict, result = null, role = null, label = null, demo = false }) {
    const record = result?.record ?? null
    const named = (line) => (label && line === THIS_COMPUTER ? label : line)
    if (verdict === null) return { state: 'pending', text: 'Checking who signed it' }
    if (record) {
        if (record.ok && verdict === 'valid')
            return { state: record.demo ? 'demo' : 'signed', text: record.signerLines.map(named).join(' · ') }
        if (record.ok) {
            // The receipt's own check passed but a later one (the report's
            // digest) did not: its signer lines would read "Signed by".
            if (verdict !== 'fails') return { state: 'unchecked', text: 'Not verified here' }
            if (UNKNOWN_SIGNER.has(result?.reason)) return { state: 'unknown', text: 'Not verified: unknown signer' }
            return { state: 'fails', text: REFUSALS[result?.reason] || 'Not verified' }
        }
        if (record.reason === 'unknown_signer') return { state: 'unknown', text: 'Not verified: unknown signer' }
        return { state: 'fails', text: record.signerLines?.[0] || 'Not verified' }
    }
    if (verdict === 'valid') {
        if (role === 'demo' || demo) return { state: 'demo', text: 'Demo key: checks only in this demo' }
        if (label) return { state: 'signed', text: label }
        return { state: 'signed', text: role === 'this_computer' ? THIS_COMPUTER : 'Signed by a pinned key' }
    }
    if (UNKNOWN_SIGNER.has(result?.reason)) return { state: 'unknown', text: 'Not verified: unknown signer' }
    if (verdict === 'fails') return { state: 'fails', text: REFUSALS[result?.reason] || 'Not verified' }
    return { state: 'unchecked', text: 'Not verified here' }
}
