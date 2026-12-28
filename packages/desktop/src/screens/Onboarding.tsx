// Recording setup: operating-system permissions and the local video engine
// that desktop-app recordings need. It is no longer a first-run gate: the
// sample and browser tasks need neither, and the recording screen checks each
// app type just in time. It stays reachable under Advanced for IT.
import { useEffect, useState } from "react";
import {
  CMD,
  engineTry,
  ffmpegRuntimeStatus,
  onFfmpegRuntimeStatus,
  openExternal,
  retryFfmpegRuntime,
} from "../lib/engine";
import { recordWindowEvent } from "../lib/usage";
import type { FfmpegRuntimeStatus, PermissionStatus } from "../lib/types";
import { Button, Card, CardHead, Callout, Pill } from "../ui/primitives";

const MAC =
  typeof navigator !== "undefined" && /Mac/i.test(navigator.platform);

// Deep links to the exact System Settings panes (macOS).
const SCREEN_PANE =
  "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture";
const UNKNOWN_CONTROL = {
  setup_mode: "unknown",
  label: "macOS app control",
  settings_url: "x-apple.systempreferences:com.apple.preference.security",
  instructions:
    "On macOS 27.3 or later, open System & App Protection Override, add the " +
    "launching app with +, then choose the apps it may control. On earlier " +
    "macOS, use Accessibility.",
};
const INPUT_PANE =
  "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent";

const UNKNOWN: PermissionStatus = {
  screen_recording: false,
  accessibility: false,
  input_monitoring: false,
};

function permissionPill(granted: boolean | null, known: boolean) {
  if (!known || granted === null) return <Pill tone="neutral">unknown</Pill>;
  return (
    <Pill tone={granted ? "ok" : "warn"}>{granted ? "granted" : "needed"}</Pill>
  );
}

export function Onboarding({ onStart }: { onStart?: () => void }) {
  const [perms, setPerms] = useState<PermissionStatus>(UNKNOWN);
  const [checked, setChecked] = useState(false);
  // False when the engine didn't answer. Its fallback is not a real answer,
  // so Desktop must not tell anyone a permission is missing.
  const [known, setKnown] = useState(false);
  const [requestingInput, setRequestingInput] = useState(false);
  const [videoRuntime, setVideoRuntime] = useState<FfmpegRuntimeStatus>({
    phase: "checking",
    source: "managed",
    runtime_version: "8.1.2-r1",
    target: "detecting",
  });

  async function refresh() {
    const p = await engineTry<PermissionStatus | null>(
      CMD.CHECK_PERMISSIONS,
      {},
      null,
    );
    setKnown(p !== null);
    setPerms(p ?? UNKNOWN);
    setChecked(true);
  }

  useEffect(() => {
    recordWindowEvent({ event: "onboarding_step_viewed", step: "recording_setup" });
    void refresh();
    void ffmpegRuntimeStatus().then(setVideoRuntime);
    let unlisten: (() => void) | undefined;
    void onFfmpegRuntimeStatus(setVideoRuntime).then((stop) => {
      unlisten = stop;
    });
    return () => unlisten?.();
  }, []);

  async function requestInputMonitoring() {
    setRequestingInput(true);
    try {
      await engineTry<PermissionStatus>(
        CMD.REQUEST_INPUT_MONITORING,
        {},
        perms,
      );
    } finally {
      await refresh();
      setRequestingInput(false);
    }
  }

  const control = perms.control_permission ?? UNKNOWN_CONTROL;
  const permissionsReady =
    !MAC ||
    (known &&
      perms.screen_recording === true &&
      perms.accessibility === true &&
      perms.input_monitoring === true);
  const videoReady = videoRuntime.phase === "ready";
  const ready = permissionsReady && videoReady;
  useEffect(() => {
    if (!ready) return;
    recordWindowEvent({ event: "onboarding_step_completed", step: "recording_setup" });
  }, [ready]);
  const videoBusy = ["checking", "downloading", "verifying"].includes(
    videoRuntime.phase,
  );

  return (
    <div className="content">
      <div className="hero">
        <h1>Recording setup</h1>
        <p>
          Recording a desktop app, a remote desktop, or Citrix needs these
          permissions and the local video engine. Browser workflows and the sample
          app don't need either.
        </p>
        <div className="row" style={{ justifyContent: "center" }}>
          {onStart && (
            <Button variant="primary" disabled={!ready} onClick={onStart}>
              Choose an app and workflow
            </Button>
          )}
          <Button variant="ghost" onClick={refresh}>
            Re-check permissions
          </Button>
        </div>
        {MAC && checked && !known && (
          <p className="hint">
            Desktop can't reach the local engine, so it can't check these
            permissions yet. If this doesn't clear, quit and reopen OpenAdapt.
          </p>
        )}
        {!permissionsReady && checked && known && (
          <p className="hint">Grant the permissions below to record desktop apps.</p>
        )}
        {permissionsReady && !videoReady && (
          <p className="hint">
            {videoBusy
              ? "Preparing the local video engine…"
              : "The local video engine needs attention below."}
          </p>
        )}
      </div>

      <div className="grid grid-2">
        {MAC && (
          <Card>
            <CardHead
              title="Screen and input permissions"
              sub="Check these permissions, then check access to the app you chose."
            />
            <div className="stack">
              <div className="row">
                {permissionPill(perms.screen_recording, known)}
                <span className="spacer" />
                <span>Screen Recording</span>
                <Button size="sm" onClick={() => openExternal(SCREEN_PANE)}>
                  Open pane
                </Button>
              </div>
              <div className="row">
                {control.setup_mode === "legacy" ? (
                  permissionPill(perms.accessibility, known)
                ) : (
                  <Pill tone="neutral">
                    {!known ? "unknown" : perms.accessibility ? "check target" : "not confirmed"}
                  </Pill>
                )}
                <span className="spacer" />
                <span>{control.label}</span>
                <Button size="sm" onClick={() => openExternal(control.settings_url)}>
                  Open settings
                </Button>
              </div>
              <p className="hint">{control.instructions}</p>
              <div className="row">
                {permissionPill(perms.input_monitoring, known)}
                <span className="spacer" />
                <span>Input Monitoring</span>
                {known && !perms.input_monitoring && (
                  <Button
                    size="sm"
                    disabled={requestingInput}
                    onClick={() => void requestInputMonitoring()}
                  >
                    {requestingInput ? "Requesting…" : "Request access"}
                  </Button>
                )}
                <Button size="sm" onClick={() => openExternal(INPUT_PANE)}>
                  Open pane
                </Button>
              </div>
            </div>
          </Card>
        )}

        <Card>
          <CardHead
            title="Local video engine"
            sub="OpenAdapt downloads its video recorder once and checks it before use."
          />
          <div className="stack">
            <div className="row">
              <Pill
                tone={
                  videoReady
                    ? "ok"
                    : videoRuntime.phase === "error" ||
                        videoRuntime.phase === "unavailable"
                      ? "warn"
                      : "neutral"
                }
              >
                {videoReady
                  ? "ready"
                  : videoBusy
                    ? "preparing"
                    : "needs attention"}
              </Pill>
              <span className="spacer" />
              <span>
                {videoBusy
                  ? "OpenAdapt is preparing video recording"
                  : videoReady
                    ? "Ready for video recording"
                    : "Video recording is not ready"}
              </span>
              {!videoBusy && !videoReady && (
                <Button
                  size="sm"
                  onClick={() =>
                    void retryFfmpegRuntime().then(setVideoRuntime)
                  }
                >
                  Retry
                </Button>
              )}
            </div>
            {videoRuntime.detail && !videoReady && (
              <Callout tone="info">{videoRuntime.detail}</Callout>
            )}
            <p className="hint">
              Video recording runs locally. Workflow data is not sent anywhere
              during setup.
            </p>
          </div>
        </Card>

      </div>
    </div>
  );
}
