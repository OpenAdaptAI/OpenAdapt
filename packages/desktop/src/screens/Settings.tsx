// Settings — deployment lane, hosted host, auth, usage stats, and updates.
// The lane is the PHI-boundary routing control (spec §1.3/§3e).
import { useEffect, useState } from "react";
import { useLocale, useT } from "../i18n/context";
import { localeNativeLabel, type LocalePreference } from "../i18n/core";
import {
  CMD,
  EVT,
  engineInvoke,
  engineTry,
  onEngineEvent,
  openExternal,
  updaterAvailable,
} from "../lib/engine";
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
import { ShadowModeCard } from "../ui/ShadowMode";
import {
  overlayPresentationEnabled,
  saveOverlayPresentation,
} from "../overlay/preferences";

// Desktop releases are `openadapt-desktop-vX.Y.Z` in the monorepo (RELEASES.md).
const RELEASES_URL = "https://github.com/OpenAdaptAI/OpenAdapt/releases";

interface Cfg {
  host: string;
  deployment_lane: DeploymentLane;
}

export function Settings({
  auth,
  onConnectCloud,
  onSignedOut,
}: {
  auth: AuthStatus;
  onConnectCloud: () => void;
  onSignedOut: () => void;
}) {
  const { t } = useT();
  const { preference, systemLocale, setLocale } = useLocale();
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
        setPrivacyError(result.error || t("settings.error.refused"));
        return;
      }
      setPrivacy(result);
      if (cmd === CMD.SET_UPDATE_CHECK) {
        setRelease(await engineTry<UpdateStatus | null>(CMD.GET_UPDATE_STATUS, {}, null));
      }
    } catch (error) {
      setPrivacyError(t("settings.error.not_saved", { error: String(error) }));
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
        setConfigError(result.error || t("settings.error.refused"));
        setCfg(await engineTry<Cfg>(CMD.GET_CONFIG, {}, cfg));
        return;
      }
      setCfg((current) => ({
        ...current,
        [key]: key === "host" && result.host ? result.host : value,
      }));
    } catch (error) {
      setConfigError(t("settings.error.not_saved", { error: String(error) }));
      setCfg(await engineTry<Cfg>(CMD.GET_CONFIG, {}, cfg));
    }
  }

  async function checkUpdate() {
    setUpdateMsg(t("settings.updates.checking"));
    try {
      const { check } = await import("@tauri-apps/plugin-updater");
      const update = await check();
      setUpdateMsg(
        update
          ? t("settings.updates.downloading", { version: update.version })
          : t("settings.updates.latest"),
      );
      if (update) {
        await update.downloadAndInstall();
        setUpdateMsg(t("settings.updates.installed", { version: update.version }));
      }
    } catch (e) {
      console.warn("update check failed", e);
      setUpdateMsg(t("settings.updates.failed"));
    }
  }

  async function setOverlayExport(next: boolean) {
    setOverlayError(null);
    try {
      await saveOverlayPresentation(next);
      setIncludeOverlay(next);
    } catch {
      setOverlayError(t("settings.overlay.error_body"));
    }
  }

  return (
    <div className="content simple">
      <div className="simple-head">
        <div>
          <h1>{t("settings.title")}</h1>
          <p className="simple-sub">{t("settings.sub")}</p>
        </div>
      </div>

      <Card>
        <CardHead
          title={t("settings.language.title")}
          sub={t("settings.language.sub")}
        />
        <Field label={t("settings.language.label")}>
          <SegControl<LocalePreference>
            value={preference}
            onChange={(v) => void setLocale(v)}
            options={[
              {
                value: "auto",
                label: t("settings.language.auto", {
                  resolved: localeNativeLabel(systemLocale),
                }),
              },
              { value: "en", label: t("settings.language.en") },
              { value: "zh-CN", label: t("settings.language.zh_CN") },
            ]}
          />
        </Field>
      </Card>

      <Card>
        <CardHead
          title={t("settings.account.title")}
          sub={
            auth.authenticated
              ? t("settings.account.connected")
              : t("settings.account.local_only")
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
              {t("settings.account.open_dashboard")}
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
              {t("settings.account.sign_out")}
            </Button>
          ) : (
            <Button variant="primary" onClick={onConnectCloud}>
              {t("settings.account.connect")}
            </Button>
          )}
        </div>
        <details className="technical">
          <summary>{t("settings.account.cloud_address")}</summary>
          <div className="technical-body">
            <Field label={t("settings.account.host")}>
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
          <Callout tone="warn" title={t("settings.error.unchanged_title")}>
            {configError}
          </Callout>
        )}
      </Card>

      <Card>
        <CardHead
          title={t("settings.data.title")}
          sub={t("settings.data.sub")}
        />
        <Field label={t("settings.data.location")}>
          <SegControl<DeploymentLane>
            value={cfg.deployment_lane}
            onChange={(v) => save("deployment_lane", v)}
            options={[
              { value: "cloud", label: t("settings.data.lane_cloud") },
              { value: "byoc", label: t("settings.data.lane_byoc") },
            ]}
          />
        </Field>
        {cfg.deployment_lane === "byoc" && (
          <Callout tone="info" title={t("settings.data.byoc_title")}>
            {t("settings.data.byoc_body")}
          </Callout>
        )}
      </Card>

      <GroundingModelCard
        policy={policy}
        host={cfg.host}
        signedIn={auth.authenticated}
        onConnectCloud={onConnectCloud}
      />

      <ShadowModeCard />

      <ApproverKeyCard />

      <Card>
        <CardHead
          title={t("settings.overlay.title")}
          sub={t("settings.overlay.sub")}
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
            {t("settings.overlay.include_label")}
            <span className="hint" style={{ display: "block" }}>
              {t("settings.overlay.include_hint")}
            </span>
          </span>
        </label>
        {overlayError && (
          <Callout tone="warn" title={t("settings.overlay.error_title")}>
            {overlayError}
          </Callout>
        )}
      </Card>

      <Card>
        <CardHead
          title={t("settings.usage.title")}
          sub={t("settings.usage.sub")}
        />
        <label className="check-row">
          <input
            type="checkbox"
            checked={privacy?.usage_stats === "share"}
            disabled={!privacy || privacy.usage_stats_managed_by_env}
            onChange={(event) =>
              void savePrivacy(CMD.SET_USAGE_STATS, { share: event.target.checked })
            }
          />
          <span>
            {t("settings.usage.share_label")}
            <span className="hint" style={{ display: "block" }}>
              {privacy?.usage_stats_managed_by_env
                ? t("settings.usage.env_hint")
                : t("settings.usage.default_hint")}
            </span>
          </span>
        </label>
        {privacyError && (
          <Callout tone="warn" title={t("settings.error.unchanged_title")}>
            {privacyError}
          </Callout>
        )}
      </Card>

      <Card>
        <CardHead
          title={t("settings.updates.title")}
          sub={
            canUpdate
              ? t("settings.updates.sub_can_update")
              : t("settings.updates.sub_manual")
          }
        />
        <div className="row">
          {canUpdate ? (
            <Button variant="ghost" onClick={checkUpdate}>
              {t("settings.updates.check_button")}
            </Button>
          ) : null}
          {canUpdate === false ? (
            <Button variant="ghost" onClick={() => void openExternal(RELEASES_URL)}>
              {t("settings.updates.releases_button")}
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
            {t("settings.updates.daily_label")}
            <span className="hint" style={{ display: "block" }}>
              {privacy?.update_check_managed_by_env
                ? t("settings.updates.daily_env_hint")
                : t("settings.updates.daily_default_hint")}
            </span>
          </span>
        </label>
        {release?.enabled ? (
          <div className="row">
            <span className="page-sub">
              {release.available && release.latest_version
                ? t("settings.updates.available_msg", {
                    latest: release.latest_version,
                    current: release.current_version,
                  })
                : release.checked_at
                  ? t("settings.updates.up_to_date_msg", { current: release.current_version })
                  : t("settings.updates.current_msg", { current: release.current_version })}
            </span>
            {release.available ? (
              <Button variant="primary" size="sm" onClick={() => void openExternal(release.url)}>
                {t("settings.updates.download_version", { version: release.latest_version })}
              </Button>
            ) : (
              <Button
                variant="ghost"
                size="sm"
                disabled={checkingRelease}
                onClick={() => void checkReleaseNow()}
              >
                {checkingRelease ? t("settings.updates.checking_short") : t("settings.updates.check_now")}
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
  const { t } = useT();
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
        title={t("settings.grounding.title")}
        sub={t("settings.grounding.sub")}
      />

      <details className="technical">
        <summary>{t("common.technical_details")}</summary>
        <div className="technical-body">
          <p className="technical-text">{t("settings.grounding.tech_body")}</p>
        </div>
      </details>

      {policy === null ? (
        <p className="page-sub" style={{ marginTop: "var(--space-3)" }}>
          {t("settings.grounding.engine_unreadable")}
        </p>
      ) : noOrgPolicy ? (
        <>
          <Field label={t("settings.grounding.ai_model")}>
            <Pill tone="ok">{t("settings.grounding.off_local")}</Pill>
          </Field>
          <p className="page-sub">
            {localOnly
              ? t("settings.grounding.no_workspace")
              : t("settings.grounding.cloud_unreachable")}
          </p>
        </>
      ) : gm === null ? (
        <p className="page-sub" style={{ marginTop: "var(--space-3)" }}>
          {t("settings.grounding.org_managed")}
        </p>
      ) : (
        <>
          <Field label={t("settings.grounding.ai_model")}>
            <Pill tone={enabled ? "warn" : "ok"}>
              {enabled ? t("settings.grounding.on") : t("settings.grounding.off_local")}
            </Pill>
          </Field>
          {enabled && (
            <>
              <ReadRow label={t("settings.grounding.provider")} value={gm!.provider} />
              {gm!.provider === "openai_compatible" && (
                <ReadRow label={t("settings.grounding.base_url")} value={gm!.base_url} />
              )}
              <ReadRow label={t("settings.grounding.model")} value={gm!.model} />
              <ReadRow label={t("settings.grounding.api_key_env")} value={gm!.api_key_env} />
              <ReadRow
                label={t("settings.grounding.phi_allowlist")}
                value={(gm!.phi_grounding_allowlist ?? []).join(", ")}
              />
              <Field label={t("settings.grounding.phi_egress")}>
                <Pill tone={gm!.phi_egress_attested ? "warn" : "ok"}>
                  {gm!.phi_egress_attested
                    ? t("settings.grounding.attested")
                    : t("settings.grounding.not_attested")}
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
            {t("settings.account.connect")}
          </Button>
        </div>
      ) : policy !== null ? (
        <div className="row" style={{ marginTop: "var(--space-4)" }}>
          <Pill tone="neutral">{t("settings.grounding.read_only")}</Pill>
          <span className="page-sub">
            {isAdmin
              ? t("settings.grounding.admin_hint")
              : t("settings.grounding.non_admin_hint")}
          </span>
          <span className="spacer" />
          <Button
            variant="ghost"
            onClick={() => openExternal(`${host}/dashboard/settings`)}
          >
            {isAdmin
              ? t("settings.grounding.manage_dashboard")
              : t("settings.grounding.open_dashboard")}
          </Button>
        </div>
      ) : null}
    </Card>
  );
}
