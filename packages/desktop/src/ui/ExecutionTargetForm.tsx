import { useEffect, useState } from "react";
import { CMD, engineTry } from "../lib/engine";
import {
  capabilityOf,
  useRuntimeCapabilities,
  type RuntimeCapabilities,
} from "../lib/runtimeCapabilities";
import type {
  CapabilityReport,
  CapabilityState,
  ExecutionTarget,
  HostWindowInfo,
  RdpPreset,
  SurfaceCapability,
  TargetBackend,
} from "../lib/types";
import { ChromeProfilePicker } from "./ChromeProfilePicker";
import { Button, Callout, Field, Pill } from "./primitives";

const RDP_PRESETS: Array<{ value: RdpPreset; label: string }> = [
  { value: "windows_app", label: "Microsoft Windows App (Windows 365 / AVD)" },
  { value: "mstsc", label: "Windows Remote Desktop (mstsc)" },
  { value: "citrix", label: "Citrix Workspace / Viewer" },
  { value: "parallels", label: "Parallels Desktop" },
];

export const TARGETS: Record<
  TargetBackend,
  { label: string; description: string }
> = {
  web: {
    label: "Browser",
    description: "A web page opened and driven by OpenAdapt.",
  },
  windows: {
    label: "Windows",
    description: "A native Windows desktop connected through the local WAA agent.",
  },
  macos: {
    label: "macOS",
    description: "One native Mac application window.",
  },
  linux: {
    label: "Linux",
    description: "One exact Linux application window through AT-SPI.",
  },
  rdp: {
    label: "RDP",
    description: "A network RDP session or a local remote-desktop client window.",
  },
  citrix: {
    label: "Citrix",
    description: "The local Citrix Workspace or Viewer session window.",
  },
};

type PillTone = "neutral" | "ok" | "run" | "warn" | "crit";

/**
 * Pill copy per detected capability state. "Available" is shown ONLY when the
 * engine's detection (openadapt_desktop/capabilities.py) reports it; before the report
 * arrives, or without an engine, the pill says the state is being checked.
 */
export const CAPABILITY_PILLS: Record<
  CapabilityState,
  { label: string; tone: PillTone }
> = {
  available: { label: "Available", tone: "ok" },
  driver_required: { label: "Driver required", tone: "warn" },
  permission_required: { label: "Permission required", tone: "warn" },
  unsupported_host: { label: "Not on this host", tone: "crit" },
};

export function capabilityPill(
  capability: SurfaceCapability | null | undefined,
): { label: string; tone: PillTone } {
  if (!capability) {
    return { label: "Checking availability", tone: "neutral" };
  }
  return (
    CAPABILITY_PILLS[capability.state] ?? {
      label: "Availability unknown",
      tone: "neutral",
    }
  );
}

export type RdpMode = "network" | "window";

export function rdpModeForTarget(target: ExecutionTarget): RdpMode {
  return target.backend === "rdp" &&
    ("rdp_window" in target || "rdp_preset" in target)
    ? "window"
    : "network";
}

export function switchRdpTransport(
  current: ExecutionTarget,
  mode: RdpMode,
): ExecutionTarget {
  const shared = {
    rdp_readiness_text: current.rdp_readiness_text,
    // An unchecked box is an answer too: it turns off an earlier "on".
    ...(current.human_yield !== undefined ? { human_yield: current.human_yield } : {}),
    ...(current.pause_on_call !== undefined
      ? { pause_on_call: current.pause_on_call }
      : {}),
  };
  return mode === "network"
    ? { backend: "rdp", rdp_host: "", ...shared }
    : {
        backend: "rdp",
        rdp_window: "",
        ...(current.session_id ? { session_id: current.session_id } : {}),
        ...shared,
      };
}

export function ExecutionTargetForm({
  target,
  onChange,
  idPrefix,
  disabled = false,
  capabilities,
  urlRequired = false,
}: {
  target: ExecutionTarget;
  onChange: (target: ExecutionTarget) => void;
  idPrefix: string;
  disabled?: boolean;
  /**
   * The caller refuses a blank page URL (the first-workflow recording does),
   * so the hint must ask for one instead of offering the bundled demo.
   */
  urlRequired?: boolean;
  /**
   * Optional pre-fetched capability report. When omitted, the form queries
   * the engine itself (get_capabilities) and degrades to "Checking
   * availability" offline. Selecting a non-available surface stays allowed:
   * the user may be configuring ahead of installing a driver or grant.
   */
  capabilities?: CapabilityReport | null;
}) {
  const selected = TARGETS[target.backend];
  const runtime = useRuntimeCapabilities();
  const rdpMode = rdpModeForTarget(target);
  const [fetched, setFetched] = useState<CapabilityReport | null>(null);
  const external = capabilities !== undefined;
  useEffect(() => {
    if (external) return;
    let cancelled = false;
    void engineTry<CapabilityReport | null>(CMD.GET_CAPABILITIES, {}, null).then(
      (report) => {
        if (!cancelled) setFetched(report);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [external]);
  const report = external ? capabilities : fetched;
  const capability = report?.surfaces?.[target.backend] ?? null;
  const pill = capabilityPill(capability);

  function selectBackend(backend: TargetBackend) {
    onChange(
      backend === "rdp"
        ? { backend: "rdp", rdp_host: "" }
        : { backend },
    );
  }

  function setField<K extends keyof ExecutionTarget>(
    key: K,
    value: ExecutionTarget[K],
  ) {
    onChange({ ...target, [key]: value });
  }

  // One change for fields that belong together. Two setField calls in a row
  // would both start from this render's target, and the second would undo
  // the first.
  function setFields(patch: Partial<ExecutionTarget>) {
    onChange({ ...target, ...patch });
  }

  return (
    <>
      <Field label="App type" htmlFor={`${idPrefix}-backend`}>
        <select
          id={`${idPrefix}-backend`}
          className="input"
          value={target.backend}
          disabled={disabled}
          aria-describedby={`${idPrefix}-backend-description`}
          onChange={(event) =>
            selectBackend(event.target.value as TargetBackend)
          }
        >
          {(Object.keys(TARGETS) as TargetBackend[]).map((backend) => (
            <option key={backend} value={backend}>
              {TARGETS[backend].label}
            </option>
          ))}
        </select>
      </Field>
      <div
        className="row target-summary"
        id={`${idPrefix}-backend-description`}
      >
        <Pill tone={pill.tone}>{pill.label}</Pill>
        <span className="page-sub">{selected.description}</span>
      </div>
      {capability && capability.state !== "available" && (
        <p className="page-sub" data-testid={`${idPrefix}-capability-detail`}>
          {capability.detail}
          {capability.remediation ? ` ${capability.remediation}` : ""}
        </p>
      )}

      <TargetFields
        target={target}
        rdpMode={rdpMode}
        setField={setField}
        setFields={setFields}
        runtime={runtime}
        switchRdpMode={(mode) => onChange(switchRdpTransport(target, mode))}
        idPrefix={idPrefix}
        disabled={disabled}
        urlRequired={urlRequired}
      />
    </>
  );
}

function TargetFields({
  target,
  rdpMode,
  setField,
  setFields,
  runtime,
  switchRdpMode,
  idPrefix,
  disabled,
  urlRequired,
}: {
  target: ExecutionTarget;
  rdpMode: RdpMode;
  setField: <K extends keyof ExecutionTarget>(
    key: K,
    value: ExecutionTarget[K],
  ) => void;
  setFields: (patch: Partial<ExecutionTarget>) => void;
  runtime: RuntimeCapabilities | null;
  switchRdpMode: (mode: RdpMode) => void;
  idPrefix: string;
  disabled: boolean;
  urlRequired: boolean;
}) {
  const presets = capabilityOf(runtime, "remote_window_presets");
  switch (target.backend) {
    case "web":
      return (
        <>
          <Field
            label="Page URL"
            hint={
              urlRequired
                ? "Enter the full address of the page you'll work in, starting with http:// or https://."
                : "Leave blank to use Flow's bundled local demonstration."
            }
            htmlFor={`${idPrefix}-web-url`}
            hintId={`${idPrefix}-web-url-hint`}
          >
            <input
              id={`${idPrefix}-web-url`}
              className="input"
              type="url"
              value={target.url ?? ""}
              disabled={disabled}
              aria-describedby={`${idPrefix}-web-url-hint`}
              onChange={(event) => setField("url", event.target.value)}
              placeholder="https://your-app.example"
              spellCheck={false}
            />
          </Field>
          <Field
            label="Signed-in browser (optional)"
            hint="The local debugging address of the browser you're signed in to. Runs then start there, already signed in, instead of in a new browser at the sign-in page."
            htmlFor={`${idPrefix}-web-cdp`}
            hintId={`${idPrefix}-web-cdp-hint`}
          >
            <input
              id={`${idPrefix}-web-cdp`}
              className="input"
              type="url"
              value={target.browser_cdp_endpoint ?? ""}
              disabled={disabled}
              aria-describedby={`${idPrefix}-web-cdp-hint`}
              onChange={(event) =>
                setField("browser_cdp_endpoint", event.target.value)
              }
              placeholder="http://127.0.0.1:9222"
              spellCheck={false}
            />
          </Field>
          <ChromeProfilePicker
            url={target.url}
            endpoint={target.browser_cdp_endpoint}
            disabled={disabled}
            idPrefix={idPrefix}
            onEndpoint={(value) => setField("browser_cdp_endpoint", value)}
          />
        </>
      );
    case "windows":
      return (
        <Field
          label="Windows connection"
          hint="The WAA agent URL on this machine or through your approved tunnel."
          htmlFor={`${idPrefix}-windows-agent`}
          hintId={`${idPrefix}-windows-agent-hint`}
        >
          <input
            id={`${idPrefix}-windows-agent`}
            className="input"
            type="url"
            value={target.agent_url ?? ""}
            disabled={disabled}
            aria-describedby={`${idPrefix}-windows-agent-hint`}
            onChange={(event) => setField("agent_url", event.target.value)}
            placeholder="http://localhost:5001"
            spellCheck={false}
          />
        </Field>
      );
    case "macos":
      return (
        <>
          <Field
            label="Mac application"
            hint="The owner application, for example TextEdit."
            htmlFor={`${idPrefix}-macos-app`}
            hintId={`${idPrefix}-macos-app-hint`}
          >
            <input
              id={`${idPrefix}-macos-app`}
              className="input"
              value={target.macos_app ?? ""}
              disabled={disabled}
              aria-describedby={`${idPrefix}-macos-app-hint`}
              onChange={(event) => setField("macos_app", event.target.value)}
              placeholder="TextEdit"
            />
          </Field>
          <Field
            label="Window title"
            hint="Optional title substring; ambiguous matches stop safely."
            htmlFor={`${idPrefix}-macos-window-title`}
            hintId={`${idPrefix}-macos-window-title-hint`}
          >
            <input
              id={`${idPrefix}-macos-window-title`}
              className="input"
              value={target.macos_window_title ?? ""}
              disabled={disabled}
              aria-describedby={`${idPrefix}-macos-window-title-hint`}
              onChange={(event) =>
                setField("macos_window_title", event.target.value)
              }
            />
          </Field>
        </>
      );
    case "linux":
      return (
        <>
          <Field
            label="Linux application"
            hint="Exact AT-SPI application name."
            htmlFor={`${idPrefix}-linux-app`}
            hintId={`${idPrefix}-linux-app-hint`}
          >
            <input
              id={`${idPrefix}-linux-app`}
              className="input"
              value={target.linux_app ?? ""}
              disabled={disabled}
              aria-describedby={`${idPrefix}-linux-app-hint`}
              onChange={(event) => setField("linux_app", event.target.value)}
              placeholder="gedit"
            />
          </Field>
          <Field
            label="Window title"
            hint="Exact top-level title; zero or multiple matches stop safely."
            htmlFor={`${idPrefix}-linux-window-title`}
            hintId={`${idPrefix}-linux-window-title-hint`}
          >
            <input
              id={`${idPrefix}-linux-window-title`}
              className="input"
              value={target.linux_window_title ?? ""}
              disabled={disabled}
              aria-describedby={`${idPrefix}-linux-window-title-hint`}
              onChange={(event) =>
                setField("linux_window_title", event.target.value)
              }
            />
          </Field>
          <label
            className="check-row"
            htmlFor={`${idPrefix}-linux-physical-input`}
          >
            <input
              id={`${idPrefix}-linux-physical-input`}
              type="checkbox"
              checked={Boolean(target.linux_allow_physical_input)}
              disabled={disabled}
              onChange={(event) =>
                setField("linux_allow_physical_input", event.target.checked)
              }
            />
            <span>
              Allow window-bound physical input if native AT-SPI action is
              unavailable
            </span>
          </label>
        </>
      );
    case "rdp":
      return (
        <>
          <fieldset
            className="field target-fieldset"
            disabled={disabled}
          >
            <legend>RDP connection</legend>
            <div className="seg radio-seg">
              {(
                [
                  ["network", "Network host"],
                  ["window", "Local client window"],
                ] as const
              ).map(([mode, label]) => (
                <label
                  key={mode}
                  className={rdpMode === mode ? "active" : ""}
                >
                  <input
                    type="radio"
                    name={`${idPrefix}-rdp-mode`}
                    value={mode}
                    checked={rdpMode === mode}
                    onChange={() => switchRdpMode(mode)}
                  />
                  <span>{label}</span>
                </label>
              ))}
            </div>
          </fieldset>
          {rdpMode === "network" ? (
            <Field
              label="RDP host"
              hint="Host name or IP only. Credentials stay in the deployment config."
              htmlFor={`${idPrefix}-rdp-host`}
              hintId={`${idPrefix}-rdp-host-hint`}
            >
              <input
                id={`${idPrefix}-rdp-host`}
                className="input"
                value={target.rdp_host ?? ""}
                disabled={disabled}
                aria-describedby={`${idPrefix}-rdp-host-hint`}
                onChange={(event) => setField("rdp_host", event.target.value)}
                placeholder="10.0.0.5"
                spellCheck={false}
              />
            </Field>
          ) : (
            <>
              <Field
                label="Remote desktop preset"
                hint={
                  presets.available
                    ? "Optional. OpenAdapt works from this computer; nothing is installed in the remote desktop."
                    : presets.reason
                }
                htmlFor={`${idPrefix}-rdp-preset`}
                hintId={`${idPrefix}-rdp-preset-hint`}
              >
                <select
                  id={`${idPrefix}-rdp-preset`}
                  className="input"
                  value={target.rdp_preset ?? ""}
                  // A preset that is already set can still be cleared.
                  disabled={disabled || (!presets.available && !target.rdp_preset)}
                  aria-describedby={`${idPrefix}-rdp-preset-hint`}
                  onChange={(event) => {
                    const val = event.target.value as RdpPreset | "";
                    setField("rdp_preset", val || undefined);
                  }}
                >
                  <option value="">Custom local client window</option>
                  {RDP_PRESETS.map((preset) => (
                    <option
                      key={preset.value}
                      value={preset.value}
                      disabled={!presets.available}
                    >
                      {preset.label}
                    </option>
                  ))}
                </select>
              </Field>
              <HostWindowPicker
                target={target}
                setFields={setFields}
                idPrefix={`${idPrefix}-rdp`}
                disabled={disabled || !presets.available}
              />
              <Field
                label="Client window owner"
                hint="Exact local app/process that paints the remote session."
                htmlFor={`${idPrefix}-rdp-window`}
                hintId={`${idPrefix}-rdp-window-hint`}
              >
                <input
                  id={`${idPrefix}-rdp-window`}
                  className="input"
                  value={target.rdp_window ?? ""}
                  disabled={disabled}
                  aria-describedby={`${idPrefix}-rdp-window-hint`}
                  onChange={(event) => setField("rdp_window", event.target.value)}
                  placeholder="WindowsApp or Microsoft Remote Desktop"
                />
              </Field>
            </>
          )}
          <RemoteWindowFields
            target={target}
            setField={setField}
            runtime={runtime}
            idPrefix={`${idPrefix}-rdp`}
            showWindowTitle={rdpMode === "window"}
            disabled={disabled}
          />
        </>
      );
    case "citrix":
      return (
        <>
          <Callout tone="info" title="Open the session first">
            OpenAdapt targets the Citrix Workspace or Viewer window already
            running on this computer. To record, name that window below by its
            owner or its title.
          </Callout>
          <Field
            label="Ready-screen text"
            hint="Stable text that confirms the intended app is open before input."
            htmlFor={`${idPrefix}-citrix-readiness`}
            hintId={`${idPrefix}-citrix-readiness-hint`}
          >
            <input
              id={`${idPrefix}-citrix-readiness`}
              className="input"
              value={target.rdp_readiness_text ?? ""}
              disabled={disabled}
              aria-describedby={`${idPrefix}-citrix-readiness-hint`}
              onChange={(event) =>
                setField("rdp_readiness_text", event.target.value)
              }
              placeholder="Customer Search"
            />
          </Field>
          <RemoteWindowFields
            target={target}
            setField={setField}
            runtime={runtime}
            idPrefix={`${idPrefix}-citrix`}
            citrix
            showWindowTitle
            disabled={disabled}
          />
        </>
      );
  }
}

function RemoteWindowFields({
  target,
  setField,
  runtime,
  idPrefix,
  citrix = false,
  showWindowTitle,
  disabled,
}: {
  target: ExecutionTarget;
  setField: <K extends keyof ExecutionTarget>(
    key: K,
    value: ExecutionTarget[K],
  ) => void;
  runtime: RuntimeCapabilities | null;
  idPrefix: string;
  citrix?: boolean;
  showWindowTitle: boolean;
  disabled: boolean;
}) {
  return (
    <>
      {citrix && (
        <Field
          label="Workspace window owner"
          hint="Optional override for a nonstandard Citrix client name."
          htmlFor={`${idPrefix}-window`}
          hintId={`${idPrefix}-window-hint`}
        >
          <input
            id={`${idPrefix}-window`}
            className="input"
            value={target.rdp_window ?? ""}
            disabled={disabled}
            aria-describedby={`${idPrefix}-window-hint`}
            onChange={(event) => setField("rdp_window", event.target.value)}
            placeholder="Citrix Viewer"
          />
        </Field>
      )}
      {showWindowTitle && (
        <Field
          label="Session window title"
          hint="Optional exact title to disambiguate multiple remote sessions."
          htmlFor={`${idPrefix}-window-title`}
          hintId={`${idPrefix}-window-title-hint`}
        >
          <input
            id={`${idPrefix}-window-title`}
            className="input"
            value={target.rdp_window_title ?? ""}
            disabled={disabled}
            aria-describedby={`${idPrefix}-window-title-hint`}
            onChange={(event) =>
              setField("rdp_window_title", event.target.value)
            }
          />
        </Field>
      )}
      {!citrix && (
        <Field
          label="Ready-screen text"
          hint="Optional stable text checked on the current remote frame before input."
          htmlFor={`${idPrefix}-readiness`}
          hintId={`${idPrefix}-readiness-hint`}
        >
          <input
            id={`${idPrefix}-readiness`}
            className="input"
            value={target.rdp_readiness_text ?? ""}
            disabled={disabled}
            aria-describedby={`${idPrefix}-readiness-hint`}
            onChange={(event) =>
              setField("rdp_readiness_text", event.target.value)
            }
          />
        </Field>
      )}
      {showWindowTitle && (
        <Field
          label="Session name (optional)"
          hint="A name for this remote session, kept with this workflow's settings. It doesn't change how a run works."
          htmlFor={`${idPrefix}-session-id`}
          hintId={`${idPrefix}-session-id-hint`}
        >
          <input
            id={`${idPrefix}-session-id`}
            className="input"
            value={target.session_id ?? ""}
            disabled={disabled}
            aria-describedby={`${idPrefix}-session-id-hint`}
            onChange={(event) => setField("session_id", event.target.value)}
            placeholder="client-a-win365"
            spellCheck={false}
          />
        </Field>
      )}
      <HumanYieldToggles
        target={target}
        setField={setField}
        runtime={runtime}
        idPrefix={idPrefix}
        disabled={disabled}
      />
    </>
  );
}

function HostWindowPicker({
  target,
  setFields,
  idPrefix,
  disabled,
}: {
  target: ExecutionTarget;
  setFields: (patch: Partial<ExecutionTarget>) => void;
  idPrefix: string;
  disabled: boolean;
}) {
  const [problem, setProblem] = useState("");
  const [windowId, setWindowId] = useState("");
  const [windows, setWindows] = useState<HostWindowInfo[]>([]);
  const [loading, setLoading] = useState(false);
  const [checked, setChecked] = useState(false);

  async function detectWindows() {
    setLoading(true);
    try {
      const res = await engineTry<{
        ok: boolean;
        windows?: HostWindowInfo[];
        error?: string;
      }>(
        CMD.LIST_HOST_WINDOWS,
        { preset: target.rdp_preset ?? null },
        { ok: false, windows: [], error: "The local engine isn't answering." },
      );
      setWindowId("");
      setWindows(res.ok && Array.isArray(res.windows) ? res.windows : []);
      setProblem(res.ok ? "" : res.error || "Desktop couldn't look for open windows.");
      setChecked(true);
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="field">
      <div className="row">
        <Button
          size="sm"
          variant="ghost"
          type="button"
          disabled={disabled || loading}
          onClick={() => void detectWindows()}
        >
          {loading ? "Checking open windows..." : "Detect open VDI windows"}
        </Button>
        {checked && windows.length === 0 && (
          <span className="page-sub">
            {problem || "No matching remote-desktop windows detected right now."}
          </span>
        )}
      </div>
      {windows.length > 0 && (
        <select
          id={`${idPrefix}-detected-window`}
          aria-label="Select detected VDI window"
          className="input"
          value={windowId}
          disabled={disabled}
          onChange={(event) => {
            const win = windows.find((w) => String(w.window_id) === event.target.value);
            setWindowId(win ? String(win.window_id) : "");
            if (!win) return;
            // Together, and with no title left over from another window.
            setFields({
              rdp_window: win.owner,
              rdp_window_title: win.title || undefined,
            });
          }}
        >
          <option value="">Choose a running remote window...</option>
          {windows.map((win) => (
            <option key={String(win.window_id)} value={String(win.window_id)}>
              {win.owner}
              {win.title ? ` - ${win.title}` : ""} ({win.preset})
            </option>
          ))}
        </select>
      )}
    </div>
  );
}

function HumanYieldToggles({
  target,
  setField,
  runtime,
  idPrefix,
  disabled,
}: {
  target: ExecutionTarget;
  setField: <K extends keyof ExecutionTarget>(
    key: K,
    value: ExecutionTarget[K],
  ) => void;
  runtime: RuntimeCapabilities | null;
  idPrefix: string;
  disabled: boolean;
}) {
  const takeover = capabilityOf(runtime, "human_yield");
  const call = capabilityOf(runtime, "pause_on_call");
  // A box that can't work can't be turned on, but one that is already on can
  // be turned off. The engine refuses to run while it stays on.
  const stuck =
    runtime !== null &&
    ((target.human_yield && !takeover.available) ||
      (target.pause_on_call && !call.available));
  return (
    <div className="field">
      <label className="check" htmlFor={`${idPrefix}-human-yield`}>
        <input
          id={`${idPrefix}-human-yield`}
          type="checkbox"
          checked={Boolean(target.human_yield)}
          disabled={disabled || (!takeover.available && !target.human_yield)}
          aria-describedby={`${idPrefix}-human-yield-reason`}
          onChange={(event) => setField("human_yield", event.target.checked)}
        />
        <span>
          Pause immediately when I move the mouse or type (human takeover)
        </span>
      </label>
      {!takeover.available && (
        <p className="page-sub" id={`${idPrefix}-human-yield-reason`}>
          {takeover.reason}
        </p>
      )}
      <label className="check" htmlFor={`${idPrefix}-pause-on-call`}>
        <input
          id={`${idPrefix}-pause-on-call`}
          type="checkbox"
          checked={Boolean(target.pause_on_call)}
          disabled={disabled || (!call.available && !target.pause_on_call)}
          aria-describedby={`${idPrefix}-pause-on-call-reason`}
          onChange={(event) => setField("pause_on_call", event.target.checked)}
        />
        <span>
          Auto-pause while a microphone or call (Teams, Zoom, Meet) is active
        </span>
      </label>
      {!call.available && (
        <p className="page-sub" id={`${idPrefix}-pause-on-call-reason`}>
          {call.reason}
        </p>
      )}
      {stuck && (
        <Callout tone="warn" title="A setting that can't work here is on">
          OpenAdapt won't start a run until you turn it off.
        </Callout>
      )}
    </div>
  );
}
