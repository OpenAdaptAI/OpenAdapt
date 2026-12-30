// Settings card for configuring a local Ollama / llama.cpp model or BYO API key
// for reading requests, drafting replies and matching a workflow. Compiled GUI replay still runs
// deterministically at 0 model calls.
import { useEffect, useState } from "react";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import type {
  LocalModelRecommendation,
  LocalModelsDetectResult,
  ModelDownloadJobState,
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
  const [detecting, setDetecting] = useState(false);
  const [detected, setDetected] = useState<LocalModelsDetectResult | null>(null);
  const [downloadJob, setDownloadJob] = useState<ModelDownloadJobState | null>(
    null,
  );
  const [confirmModel, setConfirmModel] =
    useState<LocalModelRecommendation | null>(null);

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
        scrub_remote: true,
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

  useEffect(() => {
    if (!downloadJob?.active) return;
    const timer = window.setInterval(() => {
      void engineTry<ModelDownloadJobState | null>(
        CMD.GET_MODEL_DOWNLOAD_STATUS,
        {},
        null,
      ).then((next) => {
        if (!next) return;
        setDownloadJob(next);
        if (!next.active) {
          if (next.configured && next.ollama_tag) {
            setCfg((c) => ({ ...c, model: next.ollama_tag ?? c.model }));
            setMessage(
              `Downloaded and configured ${next.ollama_tag} for local triage.`,
            );
          } else if (next.error) {
            setError(next.error);
          }
        }
      });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [downloadJob?.active]);

  async function detectHardware() {
    setDetecting(true);
    setError(null);
    setMessage(null);
    try {
      const res = await engineInvoke<LocalModelsDetectResult>(
        CMD.DETECT_LOCAL_MODELS,
        {},
      );
      setDetected(res);
      if (res.download_job?.active) {
        setDownloadJob(res.download_job);
      }
    } catch (err) {
      setError(`Could not detect local hardware: ${String(err)}`);
    } finally {
      setDetecting(false);
    }
  }

  async function startDownload(model: LocalModelRecommendation) {
    setError(null);
    setMessage(null);
    try {
      const res = await engineInvoke<{
        ok: boolean;
        job?: ModelDownloadJobState;
        error?: string;
      }>(CMD.START_MODEL_DOWNLOAD, {
        model_id: model.id,
        acknowledged_download: true,
        allow_registry_in_strict_local: true,
      });
      setConfirmModel(null);
      if (!res.ok) {
        setError(res.error || "Could not start model download.");
        return;
      }
      if (res.job) {
        setDownloadJob(res.job);
      }
    } catch (err) {
      setError(`Could not start model download: ${String(err)}`);
    }
  }

  async function cancelDownload() {
    try {
      const res = await engineInvoke<{
        ok: boolean;
        job?: ModelDownloadJobState;
      }>(CMD.CANCEL_MODEL_DOWNLOAD, {});
      if (res.job) setDownloadJob(res.job);
    } catch (err) {
      setError(`Could not cancel download: ${String(err)}`);
    }
  }

  async function testConnection() {
    setTesting(true);
    setProbe(null);
    setError(null);
    setMessage(null);
    try {
      const res = await engineInvoke<TriageConnectionTestResult>(
        CMD.TEST_TRIAGE_CONNECTION,
        // What the form says now, saved or not.
        {
          base_url: cfg.base_url,
          strict_local: cfg.strict_local,
          ...(apiKeyInput.trim() ? { api_key: apiKeyInput.trim() } : {}),
        },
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
        title="Request triage model"
        sub="Optional. Reads requests, drafts replies and suggests a workflow. Use a local model or your own API key. Saved workflows run without calling an AI model."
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
            Strict local only (refuse any non-loopback endpoint so request text
            never leaves this computer)
          </span>
        </label>
        <span className="hint">
          Before a remote call, OpenAdapt always replaces emails, phone numbers,
          IP addresses, Social Security numbers, card and account numbers,
          birth dates, record and member numbers, and names after a label such
          as "Patient:". A name inside a sentence is not found, so this is not
          de-identification.
        </span>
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

      {!cfg.strict_local && (
        <Callout tone="warn" title="Remote provider enabled">
          Request text and matching document excerpts may be sent to your AI
          provider.
        </Callout>
      )}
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
        <Button
          size="sm"
          variant="ghost"
          type="button"
          disabled={detecting}
          onClick={() => void detectHardware()}
        >
          {detecting ? "Checking this PC..." : "Find a model for this PC"}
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

      {detected && (
        <Callout
          tone="info"
          title={`Hardware detected (${detected.hardware.os_name} ${detected.hardware.arch})`}
        >
          <p className="page-sub">
            {detected.hardware.gpu_name
              ? `${detected.hardware.gpu_name} (${detected.hardware.gpu_vram_gb ?? "unknown"} GB)`
              : "Dedicated GPU not detected"}
            {` | RAM: ${detected.hardware.ram_total_gb ?? "unknown"} GB | Free disk: ${detected.hardware.disk_free_gb ?? "unknown"} GB | Ollama: ${detected.ollama_reachable ? "running" : "not detected on loopback"}`}
          </p>
          {confirmModel && (
            <Callout
              tone="warn"
              title={`Download ${confirmModel.ollama_tag}?`}
            >
              <p>
                Size: {confirmModel.download_gb} GB. License:{" "}
                {confirmModel.license}. Ollama will download this model, and
                OpenAdapt will use it for request triage.
              </p>
              <div className="row">
                <Button
                  size="sm"
                  variant="primary"
                  type="button"
                  onClick={() => void startDownload(confirmModel)}
                >
                  Download
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  type="button"
                  onClick={() => setConfirmModel(null)}
                >
                  Cancel
                </Button>
              </div>
            </Callout>
          )}
          {downloadJob && downloadJob.status !== "idle" && (
            <div className="row">
              <span>
                {downloadJob.ollama_tag}: {downloadJob.status} (
                {downloadJob.percent}%)
              </span>
              {downloadJob.active && (
                <Button
                  size="sm"
                  variant="ghost"
                  type="button"
                  onClick={() => void cancelDownload()}
                >
                  Cancel download
                </Button>
              )}
            </div>
          )}
          <ul>
            {detected.recommendations.map((rec) => (
              <li key={rec.id}>
                <strong>{rec.name}</strong> (<code>{rec.ollama_tag}</code>,{" "}
                {rec.download_gb} GB, {rec.license}){" "}
                {rec.recommended && <Pill tone="ok">Recommended</Pill>}{" "}
                {rec.installed && <Pill tone="neutral">Installed</Pill>}{" "}
                <span className="page-sub">{rec.fit_reason}</span>{" "}
                {rec.installed ? (
                  <Button
                    size="sm"
                    variant="ghost"
                    type="button"
                    onClick={() =>
                      setCfg((c) => ({ ...c, model: rec.ollama_tag }))
                    }
                  >
                    Use installed model
                  </Button>
                ) : (
                  <Button
                    size="sm"
                    variant="ghost"
                    type="button"
                    disabled={
                      !detected.ollama_reachable ||
                      Boolean(downloadJob?.active) ||
                      rec.fit === "insufficient_disk"
                    }
                    onClick={() => setConfirmModel(rec)}
                  >
                    Download and configure
                  </Button>
                )}
              </li>
            ))}
          </ul>
        </Callout>
      )}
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
