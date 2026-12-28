import { useEffect, useState } from "react";
import { useT } from "../i18n/context";
import { getActiveLocale, t as coreT } from "../i18n/core";
import { CMD, engineTry } from "../lib/engine";
import type {
  CapabilityReport,
  CapabilityState,
  ExecutionTarget,
  SurfaceCapability,
  TargetBackend,
} from "../lib/types";
import { ChromeProfilePicker } from "./ChromeProfilePicker";
import { Callout, Field, Pill } from "./primitives";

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
  const locale = getActiveLocale();
  if (!capability) {
    return {
      label: coreT("target.cap.checking", undefined, { locale }),
      tone: "neutral",
    };
  }
  const base = CAPABILITY_PILLS[capability.state];
  if (!base) {
    return {
      label: coreT("target.cap.unknown", undefined, { locale }),
      tone: "neutral",
    };
  }
  return {
    label: coreT(`target.cap.${capability.state}`, undefined, { locale }),
    tone: base.tone,
  };
}

export type RdpMode = "network" | "window";

export function rdpModeForTarget(target: ExecutionTarget): RdpMode {
  return target.backend === "rdp" && "rdp_window" in target
    ? "window"
    : "network";
}

export function switchRdpTransport(
  current: ExecutionTarget,
  mode: RdpMode,
): ExecutionTarget {
  const shared = {
    rdp_readiness_text: current.rdp_readiness_text,
  };
  return mode === "network"
    ? { backend: "rdp", rdp_host: "", ...shared }
    : { backend: "rdp", rdp_window: "", ...shared };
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
  const { t } = useT();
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

  function localizedCapabilityText(cap: SurfaceCapability): string {
    const detailKey = cap.reason_key ?? cap.detail_key;
    const detailParams = cap.reason_params ?? cap.detail_params ?? undefined;
    const detailText =
      detailKey && t(detailKey, detailParams) !== detailKey
        ? t(detailKey, detailParams)
        : cap.detail;
    const remKey = cap.remediation_key;
    const remText =
      remKey && t(remKey, cap.remediation_params ?? undefined) !== remKey
        ? t(remKey, cap.remediation_params ?? undefined)
        : cap.remediation;
    return [detailText, remText].filter(Boolean).join(" ");
  }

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

  return (
    <>
      <Field label={t("target.app_type")} htmlFor={`${idPrefix}-backend`}>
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
              {t(`target.backend.${backend}.label`)}
            </option>
          ))}
        </select>
      </Field>
      <div
        className="row target-summary"
        id={`${idPrefix}-backend-description`}
      >
        <Pill tone={pill.tone}>{pill.label}</Pill>
        <span className="page-sub">{t(`target.backend.${target.backend}.desc`)}</span>
      </div>
      {capability && capability.state !== "available" && (
        <p className="page-sub" data-testid={`${idPrefix}-capability-detail`}>
          {localizedCapabilityText(capability)}
        </p>
      )}

      <TargetFields
        target={target}
        rdpMode={rdpMode}
        setField={setField}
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
  switchRdpMode: (mode: RdpMode) => void;
  idPrefix: string;
  disabled: boolean;
  urlRequired: boolean;
}) {
  const { t } = useT();
  switch (target.backend) {
    case "web":
      return (
        <>
          <Field
            label={t("target.web.url_label")}
            hint={
              urlRequired
                ? t("target.web.url_hint_required")
                : t("target.web.url_hint_optional")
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
            label={t("target.web.cdp_label")}
            hint={t("target.web.cdp_hint")}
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
          label={t("target.windows.label")}
          hint={t("target.windows.hint")}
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
            label={t("target.macos.app_label")}
            hint={t("target.macos.app_hint")}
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
            label={t("target.window_title_label")}
            hint={t("target.macos.title_hint")}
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
            label={t("target.linux.app_label")}
            hint={t("target.linux.app_hint")}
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
            label={t("target.window_title_label")}
            hint={t("target.linux.title_hint")}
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
            <span>{t("target.linux.physical_input")}</span>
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
            <legend>{t("target.rdp.connection")}</legend>
            <div className="seg radio-seg">
              {(
                [
                  ["network", t("target.rdp.mode_network")],
                  ["window", t("target.rdp.mode_window")],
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
              label={t("target.rdp.host_label")}
              hint={t("target.rdp.host_hint")}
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
            <Field
              label={t("target.rdp.window_owner_label")}
              hint={t("target.rdp.window_owner_hint")}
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
                placeholder="Microsoft Remote Desktop"
              />
            </Field>
          )}
          <RemoteWindowFields
            target={target}
            setField={setField}
            idPrefix={`${idPrefix}-rdp`}
            showWindowTitle={rdpMode === "window"}
            disabled={disabled}
          />
        </>
      );
    case "citrix":
      return (
        <>
          <Callout tone="info" title={t("target.citrix.callout_title")}>
            {t("target.citrix.callout_body")}
          </Callout>
          <Field
            label={t("target.readiness_label")}
            hint={t("target.citrix.readiness_hint")}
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
  idPrefix: string;
  citrix?: boolean;
  showWindowTitle: boolean;
  disabled: boolean;
}) {
  const { t } = useT();
  return (
    <>
      {citrix && (
        <Field
          label={t("target.citrix.owner_label")}
          hint={t("target.citrix.owner_hint")}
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
          label={t("target.remote.title_label")}
          hint={t("target.remote.title_hint")}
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
          label={t("target.readiness_label")}
          hint={t("target.remote.readiness_hint")}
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
    </>
  );
}
