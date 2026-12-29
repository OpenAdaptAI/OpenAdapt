// Settings card for configuring multi-signal call and meeting pause detection.
import { useEffect, useState } from "react";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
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
  /** False when this build's runs can't use the list. */
  voice_copilots_reach_runs?: boolean;
}

interface CallTestSignal {
  adapter: string;
  active: boolean;
  status: string;
  error?: string | null;
}

interface CallTestResult {
  ok: boolean;
  paused: boolean;
  reasons: string[];
  signals: CallTestSignal[];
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
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void engineTry<CallDetectionConfigState>(
      CMD.GET_CALL_DETECTION_CONFIG,
      {},
      DEFAULT_CFG,
    ).then(setCfg);
  }, []);

  const voiceApps = cfg.voice_copilot_allowlist ?? [];

  function addVoiceApp() {
    const name = voiceAppInput.trim();
    if (!name) return;
    if (!voiceApps.some((item) => item.toLowerCase() === name.toLowerCase())) {
      setCfg({ ...cfg, voice_copilot_allowlist: [...voiceApps, name] });
    }
    setVoiceAppInput("");
  }

  async function save() {
    setSaving(true);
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
      setCfg(res);
      setMessage("Saved call-detection settings.");
    } catch (err) {
      setError(`Could not save call-detection settings: ${String(err)}`);
    } finally {
      setSaving(false);
    }
  }

  async function saveVaultToken(provider: "graph" | "zoom", token: string) {
    setSaving(true);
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
      setCfg(res);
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
    setError(null);
    setMessage(null);
    try {
      const res = await engineInvoke<
        CallDetectionConfigState & { ok: boolean; error?: string }
      >(CMD.CLEAR_PRESENCE_TOKEN, { provider });
      if (res.ok) {
        setCfg(res);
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
    try {
      const res = await engineInvoke<CallTestResult>(
        CMD.TEST_CALL_DETECTION,
        {},
      );
      setTestResult(res);
    } catch (err) {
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
              setCfg({ ...cfg, host_audio_camera: e.target.checked })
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
              setCfg({ ...cfg, graph_presence_enabled: e.target.checked })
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
                  setCfg({ ...cfg, graph_token_env: e.target.value })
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
              setCfg({ ...cfg, zoom_presence_enabled: e.target.checked })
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
                  setCfg({ ...cfg, zoom_token_env: e.target.value })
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
            onChange={(e) =>
              setCfg({ ...cfg, visual_call_controls: e.target.checked })
            }
          />
          <span>
            Detect visible meeting controls in remote windows (processed locally
            in memory)
          </span>
        </label>
        <Field
          label="Approved voice apps"
          hint="Apps that listen for your voice commands without pausing runs. Active calls always still pause. Don't add a browser or an app you make calls with: its microphone would no longer count as a call."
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
        {cfg.voice_copilots_reach_runs === false && (
          <p className="simple-sub">
            Runs in this version of Desktop don&rsquo;t use this list yet.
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
                    setCfg({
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
          tone={testResult.paused ? "warn" : "info"}
          title={
            testResult.paused
              ? "Active call signal detected (would pause)"
              : "All checked call signals are clear"
          }
        >
          <ul>
            {testResult.signals.map((sig) => (
              <li key={sig.adapter}>
                <strong>{sig.adapter}:</strong>{" "}
                <Pill tone={sig.active ? "warn" : "ok"}>{sig.status}</Pill>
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
