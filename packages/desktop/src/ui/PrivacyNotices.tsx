// First-launch usage-stats notice and the "update available" notice.
//
// Usage stats are on by default. The notice says so, shows what was sent, and
// turns them off in one click. It appears only while no answer is saved and no
// rule on this computer (a policy file, DO_NOT_TRACK, OPENADAPT_TELEMETRY)
// decides. Settings can change the answer.
//
// Updates: the engine checks the Desktop releases at most once a day with an
// anonymous request and reports through UPDATE_STATUS. Installing stays a
// person's step: the notice links to the release page.
import { useEffect, useRef, useState } from "react";
import { CMD, EVT, engineInvoke, engineTry, onEngineEvent, openExternal } from "../lib/engine";
import { recordWindowEvent } from "../lib/usage";
import type { PrivacySettings, UpdateStatus } from "../lib/types";
import { Button, Callout } from "./primitives";

export const USAGE_STATS_TITLE = "Anonymous usage stats are on";
export const RELEASE_NOTES_LABEL = "Get release notes by email";
export const RELEASE_NOTES_CONSENT =
  "Optional. We send release notes and setup tips from MLDSAI Inc. (OpenAdapt), 180 John St., Toronto, ON M5T 1X5. Unsubscribe any time with the link in each email or at hello@openadapt.ai. Your address isn't stored on this computer.";

export const USAGE_STATS_BODY =
  "OpenAdapt sends anonymous counts of which features are used and whether they work (app version, OS, random install ID). Never recordings, screenshots, keystrokes, window titles, file paths, or task text.";

// The last requests as the engine sent them, minus the public project key.
// Read when opened, and again on each opening.
export function RecentUsageEvents({ label }: { label: string }) {
  const [events, setEvents] = useState<unknown[] | null>(null);
  const [failed, setFailed] = useState(false);

  async function load() {
    const result = await engineTry<{ events: unknown[] } | null>(
      CMD.GET_RECENT_TELEMETRY_EVENTS,
      {},
      null,
    );
    setFailed(result === null);
    setEvents(result?.events ?? null);
  }

  return (
    <details
      className="technical"
      onToggle={(event) => {
        if (event.currentTarget.open) void load();
      }}
    >
      <summary>{label}</summary>
      <div className="technical-body">
        {failed && <p className="hint">Desktop can't read the events right now.</p>}
        {events?.length === 0 && <p className="hint">No recent events are kept on this computer.</p>}
        {events && events.length > 0 && (
          <pre
            className="mono"
            aria-label="Recent usage events"
            tabIndex={0}
            style={{ maxHeight: "16rem", overflow: "auto", whiteSpace: "pre-wrap" }}
          >
            {JSON.stringify(events, null, 2)}
          </pre>
        )}
      </div>
    </details>
  );
}

// `engineUp` re-reads once the local engine starts, so a question or notice
// isn't lost when the window opens before the engine does.
export function UsageStatsPrompt({ engineUp }: { engineUp: boolean }) {
  const [shown, setShown] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void engineTry<PrivacySettings | null>(CMD.GET_PRIVACY_SETTINGS, {}, null).then(
      (settings) => setShown(settings?.show_usage_stats_notice === true),
    );
  }, [engineUp]);

  if (!shown) return null;

  async function answer(share: boolean) {
    setBusy(true);
    setError(null);
    try {
      const result = await engineInvoke<{ ok: boolean; error?: string }>(
        CMD.SET_USAGE_STATS,
        { share },
      );
      if (!result.ok) {
        setError(result.error || "Your choice wasn't saved.");
        return;
      }
      setShown(false);
    } catch {
      setError("Your choice wasn't saved. Try again, or change it in Settings.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="shadow-prompts" aria-label="Usage stats">
      <Callout title={USAGE_STATS_TITLE}>
        <p>{USAGE_STATS_BODY}</p>
        <div className="row">
          <Button
            size="sm"
            variant="primary"
            disabled={busy}
            onClick={() => void answer(true)}
          >
            Got it
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => void answer(false)}>
            Turn off
          </Button>
        </div>
        <RecentUsageEvents label="Inspect what's sent" />
        {error && <p className="hint">{error}</p>}
        <ReleaseNotesSignup />
      </Callout>
    </div>
  );
}

// Off by default: the address field appears only after the box is ticked,
// and nothing is sent until the person presses Subscribe.
export function ReleaseNotesSignup() {
  const [open, setOpen] = useState(false);
  const [email, setEmail] = useState("");
  const [state, setState] = useState<"idle" | "sending" | "sent" | "error">("idle");
  const [message, setMessage] = useState<string | null>(null);

  if (state === "sent") {
    return <p className="hint" role="status">Thanks. Release notes will come by email.</p>;
  }

  async function subscribe() {
    setState("sending");
    setMessage(null);
    try {
      const result = await engineInvoke<{ ok: boolean; error?: string }>(
        CMD.SUBSCRIBE_RELEASE_NOTES,
        { email: email.trim() },
      );
      if (result.ok) {
        setState("sent");
        return;
      }
      setMessage(result.error || "That didn't go through.");
    } catch {
      setMessage("That didn't go through.");
    }
    setState("error");
  }

  return (
    <div className="release-notes-signup">
      <label className="row">
        <input
          type="checkbox"
          checked={open}
          onChange={(e) => setOpen(e.target.checked)}
        />
        <span>{RELEASE_NOTES_LABEL}</span>
      </label>
      {open && (
        <>
          <div className="row">
            <input
              type="email"
              aria-label="Email for release notes"
              placeholder="you@company.com"
              autoComplete="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
            />
            <Button
              size="sm"
              variant="ghost"
              disabled={state === "sending" || !email.trim()}
              onClick={() => void subscribe()}
            >
              {state === "sending" ? "Sending…" : "Subscribe"}
            </Button>
          </div>
          <p className="hint">{RELEASE_NOTES_CONSENT}</p>
          {message && <p className="hint">{message}</p>}
        </>
      )}
    </div>
  );
}

export function UpdateNotice({ engineUp }: { engineUp: boolean }) {
  const [status, setStatus] = useState<UpdateStatus | null>(null);
  const [dismissed, setDismissed] = useState<string | null>(null);
  // Bumped on every live UPDATE_STATUS event so a late initial GET cannot
  // clobber a newer available-release notice.
  const statusEpoch = useRef(0);

  useEffect(() => {
    // Outside the Tauri shell there is no event bus; the listener just stays off.
    const unlisten = onEngineEvent(EVT.UPDATE_STATUS, (next: UpdateStatus) => {
      statusEpoch.current += 1;
      setStatus(next);
    }).catch(() => null);
    return () => void unlisten.then((fn) => fn?.());
  }, []);

  useEffect(() => {
    const epochAtRequest = statusEpoch.current;
    void engineTry<UpdateStatus | null>(CMD.GET_UPDATE_STATUS, {}, null).then((first) => {
      if (!first) return;
      if (statusEpoch.current !== epochAtRequest) return;
      setStatus(first);
    });
  }, [engineUp]);

  if (!status?.enabled || !status.available || !status.latest_version) return null;
  if (dismissed === status.latest_version) return null;

  return (
    <div className="pairing-notice" role="status">
      <span>
        OpenAdapt {status.latest_version} is available. You have{" "}
        {status.current_version}.
      </span>
      <span className="allow-actions">
        <button
          type="button"
          onClick={() => {
            recordWindowEvent({ event: "update_clicked" });
            void openExternal(status.url);
          }}
        >
          Download
        </button>
      </span>
      <button
        type="button"
        aria-label="Dismiss update notice"
        onClick={() => setDismissed(status.latest_version)}
      >
        ×
      </button>
    </div>
  );
}
