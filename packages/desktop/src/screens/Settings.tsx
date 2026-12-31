// Settings — deployment lane, hosted host, auth, usage stats, and updates.
// The lane is the PHI-boundary routing control (spec §1.3/§3e).
import { useEffect, useState } from "react";
import {
  CMD,
  EVT,
  engineInvoke,
  engineTry,
  onEngineEvent,
  openExternal,
  updaterAvailable,
} from "../lib/engine";
import { recordWindowEvent } from "../lib/usage";
import type {
  AuthStatus,
  DeploymentLane,
  EffectivePolicy,
  PrivacySettings,
  UpdateStatus,
} from "../lib/types";
import {
  Button,
  Card,
  CardHead,
  Callout,
  Field,
  Pill,
  SegControl,
} from "../ui/primitives";
import { ApproverKeyCard } from "../ui/ApproverKey";
import { OsWarning } from "../ui/OsWarning";
import { RecentUsageEvents } from "../ui/PrivacyNotices";
import { CallDetectionSettingsCard } from "../ui/CallDetectionSettingsCard";
import { DiscoverySettingsCard } from "../ui/DiscoverySettingsCard";
import { ShadowModeCard } from "../ui/ShadowMode";
import { TriageSettingsCard } from "../ui/TriageSettingsCard";
import {
  overlayPresentationEnabled,
  saveOverlayPresentation,
} from "../overlay/preferences";

// Desktop releases are `openadapt-desktop-vX.Y.Z` in the monorepo (RELEASES.md).
const RELEASES_URL = "https://github.com/OpenAdaptAI/OpenAdapt/releases";

const TELEMETRY_URL = "https://openadapt.ai/telemetry";

// Why the usage-stats switch can't be changed here, by the rule the engine names.
function usageStatsLock(settings: PrivacySettings): string | null {
  const rule = settings.usage_stats_managed_by;
  if (!rule) return null;
  const state = settings.usage_stats_enabled ? "on" : "off";
  if (rule === "mdm_policy") {
    return `Turned ${state} by your organization's policy file (policy.toml) on this computer.`;
  }
  if (rule.startsWith("env:")) {
    return `Turned ${state} by the environment variable ${rule.slice(4)} on this computer.`;
  }
  if (rule === "pyproject.toml") {
    return `Turned ${state} by the pyproject.toml in the folder OpenAdapt was started from.`;
  }
  return `Turned ${state} because OpenAdapt couldn't read this computer's settings.`;
}

interface Cfg {
  host: string;
  deployment_lane: DeploymentLane;
}

export function Settings({
  auth,
  onConnectCloud,
  onSignedOut,
  onRecordWorkflow,
}: {
  auth: AuthStatus;
  onConnectCloud: () => void;
  onSignedOut: () => void;
  /** Opens the recorder with a workflow name filled in. */
  onRecordWorkflow?: (title: string) => void;
}) {
  const [cfg, setCfg] = useState<Cfg>({
    host: "https://app.openadapt.ai",
    deployment_lane: "cloud",
  });
  const [updateMsg, setUpdateMsg] = useState<string | null>(null);
  // Null until the shell says whether this build can update itself.
  const [canUpdate, setCanUpdate] = useState<boolean | null>(null);
  const [policy, setPolicy] = useState<EffectivePolicy | null>(null);
  const [includeOverlay, setIncludeOverlay] = useState(
    overlayPresentationEnabled,
  );
  const [overlayError, setOverlayError] = useState<string | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [privacy, setPrivacy] = useState<PrivacySettings | null>(null);
  const [privacyError, setPrivacyError] = useState<string | null>(null);
  const [release, setRelease] = useState<UpdateStatus | null>(null);
  const [checkingRelease, setCheckingRelease] = useState(false);

  useEffect(() => {
    engineTry<PrivacySettings | null>(CMD.GET_PRIVACY_SETTINGS, {}, null).then(setPrivacy);
    engineTry<UpdateStatus | null>(CMD.GET_UPDATE_STATUS, {}, null).then(setRelease);
    // Outside the Tauri shell there is no event bus; the listener just stays off.
    const unlisten = onEngineEvent(EVT.UPDATE_STATUS, (next: UpdateStatus) => {
      setRelease(next);
      setCheckingRelease(false);
    }).catch(() => null);
    return () => void unlisten.then((fn) => fn?.());
  }, []);

  async function savePrivacy(
    cmd: typeof CMD.SET_USAGE_STATS | typeof CMD.SET_UPDATE_CHECK,
    params: Record<string, boolean>,
  ) {
    setPrivacyError(null);
    try {
      const result = await engineInvoke<PrivacySettings & { ok: boolean; error?: string }>(
        cmd,
        params,
      );
      if (!result.ok) {
        setPrivacyError(result.error || "The setting was refused.");
        return;
      }
      setPrivacy(result);
      if (cmd === CMD.SET_UPDATE_CHECK) {
        setRelease(await engineTry<UpdateStatus | null>(CMD.GET_UPDATE_STATUS, {}, null));
      }
    } catch (error) {
      setPrivacyError(`The setting was not saved: ${String(error)}`);
    }
  }

  async function checkReleaseNow() {
    setCheckingRelease(true);
    const now = await engineTry<UpdateStatus | null>(
      CMD.GET_UPDATE_STATUS,
      { force: true },
      null,
    );
    if (now) setRelease(now);
    // The answer arrives as UPDATE_STATUS; stop waiting if it never does.
    window.setTimeout(() => setCheckingRelease(false), 8000);
  }

  useEffect(() => {
    engineTry<Cfg>(CMD.GET_CONFIG, {}, cfg).then(setCfg);
    // Tier-3 governed config (incl. the grounding model) is resolved by the
    // cloud control plane and fetched fail-closed by the engine. Read-only here;
    // degrade to null (managed-in-cloud note) if the engine cannot resolve it.
    engineTry<EffectivePolicy | null>(CMD.GET_EFFECTIVE_POLICY, {}, null).then(setPolicy);
    void updaterAvailable().then(setCanUpdate);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function save<K extends keyof Cfg>(key: K, value: Cfg[K]) {
    setConfigError(null);
    try {
      const result = await engineInvoke<{ ok: boolean; error?: string; host?: string }>(
        CMD.SET_CONFIG,
        { key, value },
      );
      if (!result.ok) {
        setConfigError(result.error || "The setting was refused.");
        setCfg(await engineTry<Cfg>(CMD.GET_CONFIG, {}, cfg));
        return;
      }
      setCfg((current) => ({
        ...current,
        [key]: key === "host" && result.host ? result.host : value,
      }));
    } catch (error) {
      setConfigError(`The setting was not saved: ${String(error)}`);
      setCfg(await engineTry<Cfg>(CMD.GET_CONFIG, {}, cfg));
    }
  }

  async function checkUpdate() {
    setUpdateMsg("Checking for updates…");
    try {
      const { check } = await import("@tauri-apps/plugin-updater");
      const update = await check();
      setUpdateMsg(
        update
          ? `Update ${update.version} available. Downloading…`
          : "You're on the latest version.",
      );
      if (update) {
        recordWindowEvent({ event: "update_clicked" });
        await update.downloadAndInstall();
        setUpdateMsg(`Installed ${update.version}. Restart to apply.`);
      }
    } catch (e) {
      console.warn("update check failed", e);
      setUpdateMsg(
        "OpenAdapt couldn't check for updates. Try again later, or get the latest version from the releases page.",
      );
    }
  }

  async function setOverlayExport(next: boolean) {
    setOverlayError(null);
    try {
      await saveOverlayPresentation(next);
      setIncludeOverlay(next);
    } catch {
      setOverlayError(
        "OpenAdapt could not save the presentation-export preference. Raw capture remains overlay-free, and the previous export setting was kept.",
      );
    }
  }

  return (
    <div className="content simple">
      <div className="simple-head">
        <div>
          <h1>Settings</h1>
          <p className="simple-sub">
            Your account, where your data stays, and how OpenAdapt works on
            this computer.
          </p>
        </div>
      </div>

      <Card>
        <CardHead
          title="Account"
          sub={
            auth.authenticated
              ? "Connected to OpenAdapt Cloud."
              : "Local only. OpenAdapt works on this computer without an account."
          }
        />
        <div className="row">
          {auth.authenticated && auth.org_id && (
            <span className="page-sub mono">{auth.org_id}</span>
          )}
          {auth.authenticated && (
            <Button
              variant="ghost"
              onClick={() => openExternal(`${cfg.host}/dashboard`)}
            >
              Open Cloud dashboard
            </Button>
          )}
          {auth.authenticated ? (
            <Button
              variant="danger"
              onClick={async () => {
                await engineInvoke(CMD.LOGOUT, {}).catch(() => {});
                onSignedOut();
              }}
            >
              Sign out
            </Button>
          ) : (
            <Button variant="primary" onClick={onConnectCloud}>
              Connect to OpenAdapt Cloud
            </Button>
          )}
        </div>
        <details className="technical">
          <summary>Cloud address (for IT)</summary>
          <div className="technical-body">
            <Field label="Host">
              <input
                className="input"
                value={cfg.host}
                onChange={(e) => setCfg((current) => ({ ...current, host: e.target.value }))}
                onBlur={(e) => void save("host", e.target.value)}
                spellCheck={false}
              />
            </Field>
            {auth.kind && <span className="page-sub mono">{auth.kind}</span>}
          </div>
        </details>
        {configError && (
          <Callout tone="warn" title="That setting didn't change">
            {configError}
          </Callout>
        )}
      </Card>

      <Card>
        <CardHead
          title="Where your data stays"
          sub="Choose where recordings and workflows live, and whether they can leave this computer."
        />
        <Field label="Data location">
          <SegControl<DeploymentLane>
            value={cfg.deployment_lane}
            onChange={(v) => save("deployment_lane", v)}
            options={[
              { value: "cloud", label: "OpenAdapt Cloud (no PHI)" },
              { value: "byoc", label: "Your own environment (PHI allowed)" },
            ]}
          />
        </Field>
        {cfg.deployment_lane === "byoc" && (
          <Callout tone="info" title="Protected data stays in your environment">
            OpenAdapt doesn't upload recordings, workflows, or fixes. When a stopped
            run is reported, only a short note about it, with no PHI, goes to
            your dashboard. Backup, sync, and security software on this
            computer can still copy its files.
          </Callout>
        )}
        {cfg.deployment_lane === "byoc" && (
          <p className="hint">
            Anonymous usage stats are separate. For strict zero egress, set
            OPENADAPT_TELEMETRY=0 or have IT turn them off in policy.toml.
          </p>
        )}
      </Card>

      <GroundingModelCard
        policy={policy}
        host={cfg.host}
        signedIn={auth.authenticated}
        onConnectCloud={onConnectCloud}
      />

      <ShadowModeCard />
      <DiscoverySettingsCard onRecord={onRecordWorkflow} />
      <TriageSettingsCard />
      <CallDetectionSettingsCard />

      <ApproverKeyCard />

      <Card>
        <CardHead
          title="On-screen controls"
          sub="A small status panel stays on top while OpenAdapt records or runs. It never shows screenshots, typed values, or record details."
        />
        <label className="check-row">
          <input
            type="checkbox"
            checked={includeOverlay}
            onChange={(event) =>
              void setOverlayExport(event.target.checked)
            }
          />
          <span>
            Include the OpenAdapt overlay in presentation exports
            <span className="hint" style={{ display: "block" }}>
              Raw recordings and evidence always exclude it. Turn this on to
              add the status and exact retained target timeline to a separate
              presentation export.
            </span>
          </span>
        </label>
        {overlayError && (
          <Callout tone="warn" title="Overlay export preference unchanged">
            {overlayError}
          </Callout>
        )}
      </Card>

      <Card>
        <CardHead
          title="Usage stats"
          sub="Anonymous counts of which features are used and whether they work. Never recordings, screenshots, keystrokes, window titles, file paths, or task text."
        />
        <label className="check-row">
          <input
            type="checkbox"
            checked={privacy?.usage_stats_enabled ?? false}
            disabled={!privacy || privacy.usage_stats_managed_by !== null}
            onChange={(event) =>
              void savePrivacy(CMD.SET_USAGE_STATS, { share: event.target.checked })
            }
          />
          <span>
            Share anonymous usage stats
            <span className="hint" style={{ display: "block" }}>
              {(privacy && usageStatsLock(privacy)) ??
                "Each event carries a random install ID, the app version, and the operating system. Turning this off deletes the ID and the recent events, and nothing is sent while it's off."}
            </span>
          </span>
        </label>
        <RecentUsageEvents label="Inspect recent events (last 10)" />
        <div className="row">
          <Button variant="ghost" size="sm" onClick={() => void openExternal(TELEMETRY_URL)}>
            What usage stats include
          </Button>
        </div>
        {privacyError && (
          <Callout tone="warn" title="That setting didn't change">
            {privacyError}
          </Callout>
        )}
      </Card>

      <Card>
        <CardHead
          title="Version and updates"
          sub={
            canUpdate
              ? "Check for a new version and install it from here."
              : "Automatic updates stay off until signed releases ship. Each new release has to be installed by hand."
          }
        />
        <div className="row">
          {canUpdate ? (
            <Button variant="ghost" onClick={checkUpdate}>
              Check for updates
            </Button>
          ) : null}
          {canUpdate === false ? (
            <Button variant="ghost" onClick={() => void openExternal(RELEASES_URL)}>
              Open the releases page
            </Button>
          ) : null}
          {updateMsg && <span className="page-sub">{updateMsg}</span>}
        </div>
        <label className="check-row" style={{ marginTop: "var(--space-3)" }}>
          <input
            type="checkbox"
            checked={privacy?.update_check ?? false}
            disabled={!privacy || privacy.update_check_managed_by_env}
            onChange={(event) =>
              void savePrivacy(CMD.SET_UPDATE_CHECK, { enabled: event.target.checked })
            }
          />
          <span>
            Check for new versions once a day
            <span className="hint" style={{ display: "block" }}>
              {privacy?.update_check_managed_by_env
                ? "Turned off on this computer by OPENADAPT_UPDATE_CHECK."
                : "An anonymous request to GitHub's release list. It sends no install id or account."}
            </span>
          </span>
        </label>
        {release?.enabled ? (
          <div className="row">
            <span className="page-sub">
              {release.available && release.latest_version
                ? `OpenAdapt ${release.latest_version} is available. You have ${release.current_version}.`
                : release.checked_at
                  ? `You have ${release.current_version}, the latest version.`
                  : `You have ${release.current_version}.`}
            </span>
            {release.available ? (
              <Button
                variant="primary"
                size="sm"
                onClick={() => {
                  recordWindowEvent({ event: "update_clicked" });
                  void openExternal(release.url);
                }}
              >
                Download {release.latest_version}
              </Button>
            ) : (
              <Button
                variant="ghost"
                size="sm"
                disabled={checkingRelease}
                onClick={() => void checkReleaseNow()}
              >
                {checkingRelease ? "Checking…" : "Check now"}
              </Button>
            )}
          </div>
        ) : null}
        <div style={{ marginTop: "var(--space-4)" }}>
          <OsWarning />
        </div>
      </Card>
    </div>
  );
}

// A single read-only label/value line for the governed grounding config.
function ReadRow({ label, value }: { label: string; value: string }) {
  return (
    <Field label={label}>
      <span className="page-sub mono">{value || "—"}</span>
    </Field>
  );
}

// Grounding model — an admin-scoped Tier-3 egress capability resolved from the
// cloud effective policy. READ-ONLY on the desktop: the canonical write path is
// the cloud dashboard (the desktop never writes Tier-2/3 locally). Off by
// default, fail-closed. The raw API key is never shown — only the env-var NAME.
function GroundingModelCard({
  policy,
  host,
  signedIn,
  onConnectCloud,
}: {
  policy: EffectivePolicy | null;
  host: string;
  signedIn: boolean;
  onConnectCloud: () => void;
}) {
  const gm = policy?.grounding_model ?? null;
  const isAdmin = Boolean(policy?.is_admin);
  const enabled = Boolean(gm?.enabled);
  // The engine's fail-closed default is not an organization's policy: neither
  // Cloud nor a saved copy answered. With nobody signed in, there is no
  // organization at all, so the card must not point to an admin.
  const noOrgPolicy = policy?.source === "fail-closed-default";
  const localOnly = noOrgPolicy && !signedIn;

  return (
    <Card>
      <CardHead
        title="How OpenAdapt finds buttons and fields"
        sub="It works on this computer by default. An AI model is used only as a last resort, and only if your admin turns it on."
      />

      <details className="technical">
        <summary>Technical details</summary>
        <div className="technical-body">
          <p className="technical-text">
            Targets are located with a local ladder (structural and OCR) that
            makes no outbound calls. The grounding-model rung is consulted only
            when the local rungs can't locate a target on a surface with no
            usable text. Turning the rung on doesn't by itself send pixels off
            this computer; model-grounding egress is a separate opt-in. In PHI
            mode, egress is allowed only to attested allowlisted endpoints, and
            public aggregators are blocked unless a signed BAA is attested.
          </p>
        </div>
      </details>

      {policy === null ? (
        <p className="page-sub" style={{ marginTop: "var(--space-3)" }}>
          Desktop can't read this setting from the local engine right now.
        </p>
      ) : noOrgPolicy ? (
        <>
          <Field label="AI model">
            <Pill tone="ok">Off (local only)</Pill>
          </Field>
          <p className="page-sub">
            {localOnly
              ? "No OpenAdapt Cloud workspace is connected, so the model stays off and OpenAdapt finds buttons and fields on this computer only. Connect a workspace to use your organization's setting."
              : "OpenAdapt Cloud can't be reached and there's no saved copy of your organization's setting, so the model stays off for now."}
          </p>
        </>
      ) : gm === null ? (
        <p className="page-sub" style={{ marginTop: "var(--space-3)" }}>
          Your organization manages this setting in OpenAdapt Cloud. Sign in
          and open the dashboard to see or change it.
        </p>
      ) : (
        <>
          <Field label="AI model">
            <Pill tone={enabled ? "warn" : "ok"}>{enabled ? "On" : "Off (local only)"}</Pill>
          </Field>
          {enabled && (
            <>
              <ReadRow label="Provider" value={gm!.provider} />
              {gm!.provider === "openai_compatible" && (
                <ReadRow label="Base URL" value={gm!.base_url} />
              )}
              <ReadRow label="Model" value={gm!.model} />
              <ReadRow label="API key env var" value={gm!.api_key_env} />
              <ReadRow
                label="PHI allowlist"
                value={(gm!.phi_grounding_allowlist ?? []).join(", ")}
              />
              <Field label="PHI egress to public aggregator">
                <Pill tone={gm!.phi_egress_attested ? "warn" : "ok"}>
                  {gm!.phi_egress_attested ? "Attested (BAA)" : "Not attested"}
                </Pill>
              </Field>
            </>
          )}
        </>
      )}

      {localOnly ? (
        <div className="row" style={{ marginTop: "var(--space-4)" }}>
          <span className="spacer" />
          <Button variant="ghost" onClick={onConnectCloud}>
            Connect to OpenAdapt Cloud
          </Button>
        </div>
      ) : policy !== null ? (
        <div className="row" style={{ marginTop: "var(--space-4)" }}>
          <Pill tone="neutral">read-only</Pill>
          <span className="page-sub">
            {isAdmin
              ? "Admins change this in the OpenAdapt Cloud dashboard."
              : "Only an organization admin can change this."}
          </span>
          <span className="spacer" />
          <Button
            variant="ghost"
            onClick={() => openExternal(`${host}/dashboard/settings`)}
          >
            {isAdmin ? "Manage in cloud dashboard" : "Open cloud dashboard"}
          </Button>
        </div>
      ) : null}
    </Card>
  );
}
