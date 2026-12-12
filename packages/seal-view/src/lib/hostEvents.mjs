// The host's telemetry (SealPage's host.onEvent): event names and payloads
// the page reports, with no analytics vendor or site event names. A callback
// that throws never stops the page.

/** emit(name, props) calling the host's onEvent, or nothing when there is none. */
export function hostEmitter(onEvent) {
    return (name, props) => {
        if (typeof onEvent !== 'function') return
        try {
            onEvent(name, props)
        } catch {
            // The host's own problem; the check and the page go on.
        }
    }
}

/** The 'verify_click' payload: a changed copy (`option`), or the originals ('verify' or 'restore'). */
export const verifyClickProps = (option, mode = 'verify') => (option ? { mode: 'tamper', tamper_id: option.id } : { mode })
