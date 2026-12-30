// Settings card for configuring multi-signal call and meeting pause detection.
import { useEffect, useRef, useState } from "react";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { capabilityOf, useRuntimeCapabilities } from "../lib/runtimeCapabilities";
import { Button, Callout, Card, CardHead, Field, Pill } from "./primitives";

export interface CallDetectionConfigState {
  host_audio_camera: boolean;
  graph_presence_enabled: boolean;
  graph_token_env: string;
  graph_token_present?: boolean;
  graph_token_source?: string;
  zoom_presence_enabled: boolean;
  zoom_token_env: string;
  zoom_token_present?: boolean;
  zoom_token_source?: string;
  visual_call_controls: boolean;
  pause_on_stale_required: boolean;
  clear_hold_s: number;
  /** Apps that may use the microphone without pausing a run. */
  voice_copilot_allowlist?: string[];
  /** False when nothing can look for meeting controls on the screen. */
  visual_call_controls_supported?: boolean;
}

interface CallTestSignal {
  adapter: string;
  active: boolean;
  /** False when the check couldn't run or got no answer. */
  checked?: boolean;
  status: string;
  error?: string | null;
}

interface CallTestResult {
  ok: boolean;
  paused: boolean;
  /** What the checks together establish. Missing counts as no coverage. */
  coverage?: "active_call" | "verified_clear" | "incomplete_coverage" | "no_coverage";
  reasons: string[];
  signals: CallTestSignal[];
}

function testTitle(result: CallTestResult): string {
  switch (result.coverage) {
    case "active_call":
      return "Active call signal detected (would pause)";
    case "verified_clear":
      return "All checked call signals are clear";
    case "incomplete_coverage":
      return result.paused
        ? "Some call checks couldn't run (would pause)"
        : "Some call checks couldn't run. A call could be missed";
    default:
      if (result.signals.length === 0) return "No call checks are turned on";
      return result.paused
        ? "No call check could run (would pause)"
        : "No call check could run. A call would be missed";
  }
}

/** Green only for a check that ran and found nothing. */
function signalTone(signal: CallTestSignal): "ok" | "warn" | "neutral" {
  if (signal.active || signal.error || signal.checked !== true) return "warn";
  return signal.status === "voice_app_listening" ? "neutral" : "ok";
}

const DEFAULT_CFG: CallDetectionConfigState = {
  host_audio_camera: true,
  graph_presence_enabled: false,
  graph_token_env: "OPENADAPT_GRAPH_ACCESS_TOKEN",
  zoom_presence_enabled: false,
  zoom_token_env: "OPENADAPT_ZOOM_ACCESS_TOKEN",
  visual_call_controls: false,
  pause_on_stale_required: true,
  clear_hold_s: 15,
  voice_copilot_allowlist: [],
};

export function CallDetectionSettingsCard() {
  const [cfg, setCfg] = useState<CallDetectionConfigState>(DEFAULT_CFG);
  const [graphTokenInput, setGraphTokenInput] = useState("");
  const [zoomTokenInput, setZoomTokenInput] = useState("");
  const [voiceAppInput, setVoiceAppInput] = useState("");
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<CallTestResult | null>(null);
  const checkId = useRef(0);
  const runtime = useRuntimeCapabilities();
  const callChecksWork =
    capabilityOf(runtime, "call_presence_host_audio").available ||
    capabilityOf(runtime, "call_presence_graph_zoom").available;
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void engineTry<CallDetectionConfigState>(
      CMD.GET_CALL_DETECTION_CONFIG,
      {},
      DEFAULT_CFG,
    ).then(setCfg);
  }, []);

  // A result describes the settings it was checked with. Dropping it also
  // drops the answer of a check that is still running.
  function clearCheck() {
    checkId.current += 1;
    setTestResult(null);
  }

  function changeCfg(next: CallDetectionConfigState) {
    clearCheck();
    setCfg(next);
  }

  const voiceApps = cfg.voice_copilot_allowlist ?? [];

  function addVoiceApp() {
    const name = voiceAppInput.trim();
    if (!name) return;
    if (!voiceApps.some((item) => item.toLowerCase() === name.toLowerCase())) {
      changeCfg({ ...cfg, voice_copilot_allowlist: [...voiceApps, name] });
    }
    setVoiceAppInput("");
  }

  async function save() {
    setSaving(true);
    clearCheck();
    setError(null);
    setMessage(null);
    try {
      const res = await engineInvoke<
        CallDetectionConfigState & { ok: boolean; error?: string }
      >(CMD.SET_CALL_DETECTION_CONFIG, {
        host_audio_camera: cfg.host_audio_camera,
        graph_presence_enabled: cfg.graph_presence_enabled,
        graph_token_env: cfg.graph_token_env,
        zoom_presence_enabled: cfg.zoom_presence_enabled,
        zoom_token_env: cfg.zoom_token_env,
        visual_call_controls: cfg.visual_call_controls,
        pause_on_stale_required: cfg.pause_on_stale_required,
        clear_hold_s: cfg.clear_hold_s,
        voice_copilot_allowlist: voiceApps,
      });
      if (!res.ok) {
        setError(res.error || "Could not save call-detection settings.");
        return;
      }
      changeCfg(res);
      setMessage("Saved call-detection settings.");
    } catch (err) {
      setError(`Could not save call-detection settings: ${String(err)}`);
    } finally {
      setSaving(false);
    }
  }

  async function saveVaultToken(provider: "graph" | "zoom", token: string) {
    setSaving(true);
    clearCheck();
    setError(null);
    setMessage(null);
    try {
      const res = await engineInvoke<
        CallDetectionConfigState & { ok: boolean; error?: string }
      >(CMD.SET_PRESENCE_TOKEN, { provider, token });
      if (!res.ok) {
        setError(res.error || "Could not store token in local vault.");
        return;
      }
      changeCfg(res);
      if (provider === "graph") setGraphTokenInput("");
      if (provider === "zoom") setZoomTokenInput("");
      setMessage(
        `Saved ${provider === "graph" ? "Microsoft Graph" : "Zoom"} token in local 0600 vault.`,
      );
    } catch (err) {
      setError(`Could not store token: ${String(err)}`);
    } finally {
      setSaving(false);
    }
  }

  async function clearVaultToken(provider: "graph" | "zoom") {
    setSaving(true);
    clearCheck();
    setError(null);
    setMessage(null);
    try {
      const res = await engineInvoke<
        CallDetectionConfigState & { ok: boolean; error?: string }
      >(CMD.CLEAR_PRESENCE_TOKEN, { provider });
      if (res.ok) {
        changeCfg(res);
        setMessage(
          `Cleared ${provider === "graph" ? "Microsoft Graph" : "Zoom"} token from local vault.`,
        );
      }
    } catch (err) {
      setError(`Could not clear token: ${String(err)}`);
    } finally {
      setSaving(false);
    }
  }

  async function testSignals() {
    setTesting(true);
    setError(null);
    clearCheck();
    const id = checkId.current;
    try {
      const res = await engineInvoke<CallTestResult>(
        CMD.TEST_CALL_DETECTION,
        {},
      );
      if (id !== checkId.current) return;
      if (res.ok) setTestResult(res);
      else setError("Signal check failed.");
    } catch (err) {
      setTestResult(null);
      setError(`Signal check failed: ${String(err)}`);
    } finally {
      setTesting(false);
    }
  }

  return (
    <Card>
      <CardHead
        title="Call and meeting pause"
        sub="Pause automation automatically during calls on this PC, inside a remote desktop, or on another device. Reads call status only, never call content."
      />
      <div className="field">
        <label className="check" htmlFor="call-host-audio">
          <input
            id="call-host-audio"
            type="checkbox"
            checked={cfg.host_audio_camera}
            onChange={(e) =>
              changeCfg({ ...cfg, host_audio_camera: e.target.checked })
            }
          />
          <span>
            Host microphone and camera activity (local, catches redirected VDI
            audio)
          </span>
        </label>
        <label className="check" htmlFor="call-graph-presence">
          <input
            id="call-graph-presence"
            type="checkbox"
            checked={cfg.graph_presence_enabled}
            onChange={(e) =>
              changeCfg({ ...cfg, graph_presence_enabled: e.target.checked })
            }
          />
          <span>
            Microsoft Teams presence via Microsoft Graph (catches calls on any
            device or unredirected VDI)
          </span>
        </label>
        {cfg.graph_presence_enabled && (
          <div className="field">
            <Field
              label="Microsoft Graph token (local vault)"
              hint={
                cfg.graph_token_present
                  ? `Connected via ${cfg.graph_token_source === "in_app" ? "local 0600 vault" : `env ${cfg.graph_token_env}`}.`
                  : "Paste a Graph Presence.Read token here to store locally (0600), or use an environment variable below."
              }
              htmlFor="call-graph-vault"
            >
              <div className="row" style={{ gap: 6 }}>
                <input
                  id="call-graph-vault"
                  type="password"
                  className="input"
                  value={graphTokenInput}
                  onChange={(e) => setGraphTokenInput(e.target.value)}
                  placeholder="Optional in-app Graph token"
                  autoComplete="off"
                />
                <Button
                  size="sm"
                  disabled={saving || graphTokenInput.trim().length < 8}
                  onClick={() => saveVaultToken("graph", graphTokenInput)}
                >
                  Save token
                </Button>
                {cfg.graph_token_source === "in_app" && (
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={saving}
                    onClick={() => clearVaultToken("graph")}
                  >
                    Clear
                  </Button>
                )}
              </div>
            </Field>
            <Field
              label="Or environment variable name"
              hint="Enter the environment variable name on this PC, not the token value."
              htmlFor="call-graph-env"
            >
              <input
                id="call-graph-env"
                className="input"
                value={cfg.graph_token_env}
                onChange={(e) =>
                  changeCfg({ ...cfg, graph_token_env: e.target.value })
                }
                spellCheck={false}
              />
            </Field>
          </div>
        )}
        <label className="check" htmlFor="call-zoom-presence">
          <input
            id="call-zoom-presence"
            type="checkbox"
            checked={cfg.zoom_presence_enabled}
            onChange={(e) =>
              changeCfg({ ...cfg, zoom_presence_enabled: e.target.checked })
            }
          />
          <span>Zoom presence status (catches Zoom meetings and phone calls)</span>
        </label>
        {cfg.zoom_presence_enabled && (
          <div className="field">
            <Field
              label="Zoom token (local vault)"
              hint={
                cfg.zoom_token_present
                  ? `Connected via ${cfg.zoom_token_source === "in_app" ? "local 0600 vault" : `env ${cfg.zoom_token_env}`}.`
                  : "Paste a Zoom presence token here to store locally (0600), or use an environment variable below."
              }
              htmlFor="call-zoom-vault"
            >
              <div className="row" style={{ gap: 6 }}>
                <input
                  id="call-zoom-vault"
                  type="password"
                  className="input"
                  value={zoomTokenInput}
                  onChange={(e) => setZoomTokenInput(e.target.value)}
                  placeholder="Optional in-app Zoom token"
                  autoComplete="off"
                />
                <Button
                  size="sm"
                  disabled={saving || zoomTokenInput.trim().length < 8}
                  onClick={() => saveVaultToken("zoom", zoomTokenInput)}
                >
                  Save token
                </Button>
                {cfg.zoom_token_source === "in_app" && (
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={saving}
                    onClick={() => clearVaultToken("zoom")}
                  >
                    Clear
                  </Button>
                )}
              </div>
            </Field>
            <Field
              label="Or environment variable name"
              hint="Enter the environment variable name on this PC, not the token value."
              htmlFor="call-zoom-env"
            >
              <input
                id="call-zoom-env"
                className="input"
                value={cfg.zoom_token_env}
                onChange={(e) =>
                  changeCfg({ ...cfg, zoom_token_env: e.target.value })
                }
                spellCheck={false}
              />
            </Field>
          </div>
        )}
        <label className="check" htmlFor="call-visual-controls">
          <input
            id="call-visual-controls"
            type="checkbox"
            checked={cfg.visual_call_controls}
            disabled={
              cfg.visual_call_controls_supported === false && !cfg.visual_call_controls
            }
            onChange={(e) =>
              changeCfg({ ...cfg, visual_call_controls: e.target.checked })
            }
          />
          <span>
            Detect visible meeting controls in remote windows (processed locally
            in memory)
            {cfg.visual_call_controls_supported === false &&
              ". Not available in this version."}
          </span>
        </label>
        <Field
          label="Approved voice apps"
          hint="Apps that listen for your voice commands without pausing runs. While one listens, a call still pauses a run only if another check above is turned on, works, and sees it. Don't add a browser or an app you make calls with: its microphone would no longer count as a call."
          htmlFor="call-voice-app"
        >
          <div className="row" style={{ gap: 6 }}>
            <input
              id="call-voice-app"
              className="input"
              value={voiceAppInput}
              maxLength={128}
              placeholder="The app's name, such as app.exe"
              spellCheck={false}
              autoComplete="off"
              onChange={(e) => setVoiceAppInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  addVoiceApp();
                }
              }}
            />
            <Button
              size="sm"
              type="button"
              disabled={!voiceAppInput.trim()}
              onClick={addVoiceApp}
            >
              Add app
            </Button>
          </div>
        </Field>
        <ul className="simple-sub" aria-label="What runs can check here">
          <li>Microphone and camera: {capabilityOf(runtime, "call_presence_host_audio").reason}</li>
          <li>Teams and Zoom: {capabilityOf(runtime, "call_presence_graph_zoom").reason}</li>
        </ul>
        {callChecksWork && (
          <p className="simple-sub">
            Runs use these checks only in desktop and remote-window apps, and
            only where auto-pause for calls is turned on under “Where it runs”.
            Runs in a browser don’t pause for calls.
          </p>
        )}
        {voiceApps.length > 0 && (
          <ul className="voice-app-list" aria-label="Approved voice apps">
            {voiceApps.map((name) => (
              <li key={name}>
                <span className="mono">{name}</span>
                <Button
                  size="sm"
                  variant="ghost"
                  type="button"
                  aria-label={`Remove ${name}`}
                  onClick={() =>
                    changeCfg({
                      ...cfg,
                      voice_copilot_allowlist: voiceApps.filter((item) => item !== name),
                    })
                  }
                >
                  Remove
                </Button>
              </li>
            ))}
          </ul>
        )}
      </div>
      <div className="row">
        <Button
          size="sm"
          variant="primary"
          type="button"
          disabled={saving}
          onClick={() => void save()}
        >
          {saving ? "Saving..." : "Save call-pause settings"}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          type="button"
          disabled={testing}
          onClick={() => void testSignals()}
        >
          {testing ? "Checking signals..." : "Check signals now"}
        </Button>
      </div>
      {testResult && (
        <Callout
          tone={testResult.coverage === "verified_clear" ? "info" : "warn"}
          title={testTitle(testResult)}
        >
          <ul>
            {testResult.signals.map((sig) => (
              <li key={sig.adapter}>
                <strong>{sig.adapter}:</strong>{" "}
                <Pill tone={signalTone(sig)}>{sig.status}</Pill>
                {sig.error ? ` (${sig.error})` : ""}
              </li>
            ))}
          </ul>
        </Callout>
      )}
      {message && <p className="page-sub">{message}</p>}
      {error && (
        <Callout tone="warn" title="Call-detection error">
          {error}
        </Callout>
      )}
    </Card>
  );
}
