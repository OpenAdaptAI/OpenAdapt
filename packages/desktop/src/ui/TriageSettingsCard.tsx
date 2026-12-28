// Settings card for configuring a local Ollama / llama.cpp model or BYO API key
// for ticket triage and workflow auto-selection. Compiled GUI replay still runs
// deterministically at 0 model calls.
import { useEffect, useState } from "react";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import type {
  TriageConfigState,
  TriageConnectionTestResult,
} from "../lib/types";
import { Button, Callout, Card, CardHead, Field, Pill } from "./primitives";

const DEFAULT_CONFIG: TriageConfigState = {
  base_url: "http://127.0.0.1:11434/v1",
  model: "muse-glimmer-1.5:30b",
  strict_local: true,
  scrub_remote: true,
  has_api_key: false,
};

export function TriageSettingsCard() {
  const [cfg, setCfg] = useState<TriageConfigState>(DEFAULT_CONFIG);
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [probe, setProbe] = useState<TriageConnectionTestResult | null>(null);

  useEffect(() => {
    void engineTry<TriageConfigState>(
      CMD.GET_TRIAGE_CONFIG,
      {},
      DEFAULT_CONFIG,
    ).then(setCfg);
  }, []);

  async function save(clearApiKey = false) {
    setSaving(true);
    setError(null);
    setMessage(null);
    try {
      const res = await engineInvoke<
        TriageConfigState & { ok: boolean; error?: string }
      >(CMD.SET_TRIAGE_CONFIG, {
        base_url: cfg.base_url,
        model: cfg.model,
        strict_local: cfg.strict_local,
        scrub_remote: cfg.scrub_remote,
        ...(apiKeyInput.trim() ? { api_key: apiKeyInput.trim() } : {}),
        ...(clearApiKey ? { clear_api_key: true } : {}),
      });
      if (!res.ok) {
        setError(res.error || "Could not save model settings.");
        return;
      }
      setCfg(res);
      setApiKeyInput("");
      setMessage(
        clearApiKey
          ? "Saved settings and cleared the API key."
          : "Saved local/BYO model settings.",
      );
    } catch (err) {
      setError(`Could not save model settings: ${String(err)}`);
    } finally {
      setSaving(false);
    }
  }

  async function testConnection() {
    setTesting(true);
    setError(null);
    setMessage(null);
    try {
      const res = await engineInvoke<TriageConnectionTestResult>(
        CMD.TEST_TRIAGE_CONNECTION,
        {},
      );
      setProbe(res);
      if (!res.reachable && res.error) {
        setError(res.error);
      }
    } catch (err) {
      setError(`Connection test failed: ${String(err)}`);
    } finally {
      setTesting(false);
    }
  }

  return (
    <Card>
      <CardHead
        title="Local model and BYO API (triage)"
        sub="Optional model for reading incoming tickets and choosing a workflow. Compiled GUI replay still runs at 0 model calls."
      />

      <div className="row">
        <Pill tone={cfg.strict_local ? "ok" : "warn"}>
          {cfg.strict_local ? "Local only" : "Remote API allowed"}
        </Pill>
        <Button
          size="sm"
          variant="ghost"
          type="button"
          onClick={() =>
            setCfg((c) => ({
              ...c,
              base_url: "http://127.0.0.1:11434/v1",
              model: c.model || "muse-glimmer-1.5:30b",
              strict_local: true,
            }))
          }
        >
          Local Ollama
        </Button>
        <Button
          size="sm"
          variant="ghost"
          type="button"
          onClick={() =>
            setCfg((c) => ({
              ...c,
              base_url: "http://127.0.0.1:8080/v1",
              strict_local: true,
            }))
          }
        >
          Local llama.cpp
        </Button>
        <Button
          size="sm"
          variant="ghost"
          type="button"
          onClick={() =>
            setCfg((c) => ({
              ...c,
              base_url: "https://api.openai.com/v1",
              strict_local: false,
            }))
          }
        >
          BYO OpenAI-compatible API
        </Button>
      </div>

      <Field
        label="Model endpoint URL"
        hint="Loopback URL for Ollama or llama.cpp, or an HTTPS endpoint when strict local mode is off."
        htmlFor="triage-base-url"
      >
        <input
          id="triage-base-url"
          className="input"
          value={cfg.base_url}
          onChange={(e) => setCfg({ ...cfg, base_url: e.target.value })}
          spellCheck={false}
        />
      </Field>

      <Field
        label="Model name"
        hint="Recommended local Ollama models: muse-glimmer-1.5:30b (24 GB VRAM), qwen4:35b-a3b (48 GB RAM/unified memory or quantized GGUF), or gemma4:12b (16 GB VRAM)."
        htmlFor="triage-model"
      >
        <input
          id="triage-model"
          className="input"
          value={cfg.model}
          onChange={(e) => setCfg({ ...cfg, model: e.target.value })}
          spellCheck={false}
        />
      </Field>

      <div className="field">
        <label className="check" htmlFor="triage-strict-local">
          <input
            id="triage-strict-local"
            type="checkbox"
            checked={cfg.strict_local}
            onChange={(e) =>
              setCfg({ ...cfg, strict_local: e.target.checked })
            }
          />
          <span>
            Strict local only (refuse any non-loopback endpoint so ticket data
            never leaves this computer)
          </span>
        </label>
        <label className="check" htmlFor="triage-scrub-remote">
          <input
            id="triage-scrub-remote"
            type="checkbox"
            checked={cfg.scrub_remote}
            onChange={(e) =>
              setCfg({ ...cfg, scrub_remote: e.target.checked })
            }
          />
          <span>
            Scrub emails, phone numbers, and IP addresses before calling a
            remote BYO API
          </span>
        </label>
      </div>

      <Field
        label="BYO API key (optional)"
        hint={
          cfg.has_api_key
            ? "An API key is stored in memory for this session. Enter a new key to replace it."
            : "Leave blank for local Ollama or llama.cpp. Never saved in plain config files."
        }
        htmlFor="triage-api-key"
      >
        <input
          id="triage-api-key"
          className="input"
          type="password"
          value={apiKeyInput}
          onChange={(e) => setApiKeyInput(e.target.value)}
          placeholder={cfg.has_api_key ? "Stored (enter to replace)" : "Optional"}
          autoComplete="off"
        />
      </Field>

      <div className="row">
        <Button
          size="sm"
          variant="primary"
          type="button"
          disabled={saving}
          onClick={() => void save(false)}
        >
          {saving ? "Saving..." : "Save model settings"}
        </Button>
        <Button
          size="sm"
          variant="ghost"
          type="button"
          disabled={testing}
          onClick={() => void testConnection()}
        >
          {testing ? "Testing..." : "Test connection"}
        </Button>
        {cfg.has_api_key && (
          <Button
            size="sm"
            variant="ghost"
            type="button"
            disabled={saving}
            onClick={() => void save(true)}
          >
            Clear API key
          </Button>
        )}
      </div>

      {probe && probe.reachable && (
        <Callout tone="info" title={`Connected to ${probe.base_url}`}>
          {probe.models.length > 0 ? (
            <div className="row">
              <span>Detected models:</span>
              {probe.models.slice(0, 8).map((m) => (
                <Button
                  key={m}
                  size="sm"
                  variant="ghost"
                  type="button"
                  onClick={() => setCfg((c) => ({ ...c, model: m }))}
                >
                  {m}
                </Button>
              ))}
            </div>
          ) : (
            <span>Endpoint is reachable (no models listed).</span>
          )}
        </Callout>
      )}
      {message && <p className="page-sub">{message}</p>}
      {error && (
        <Callout tone="warn" title="Model setting error">
          {error}
        </Callout>
      )}
    </Card>
  );
}
