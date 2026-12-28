// Recording setup: operating-system permissions and the local video engine
// that desktop-app recordings need. It is no longer a first-run gate: the
// sample and browser tasks need neither, and the recording screen checks each
// app type just in time. It stays reachable under Advanced for IT.
import { useEffect, useState } from "react";
import { useT } from "../i18n/context";
import {
  CMD,
  engineTry,
  ffmpegRuntimeStatus,
  onFfmpegRuntimeStatus,
  openExternal,
  retryFfmpegRuntime,
} from "../lib/engine";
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

function PermissionPill({ granted, known }: { granted: boolean | null; known: boolean }) {
  const { t } = useT();
  if (!known || granted === null) return <Pill tone="neutral">{t("onboarding.perms.unknown")}</Pill>;
  return (
    <Pill tone={granted ? "ok" : "warn"}>
      {granted ? t("onboarding.perms.granted") : t("onboarding.perms.needed")}
    </Pill>
  );
}

export function Onboarding({ onStart }: { onStart?: () => void }) {
  const { t } = useT();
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
  const videoBusy = ["checking", "downloading", "verifying"].includes(
    videoRuntime.phase,
  );

  return (
    <div className="content">
      <div className="hero">
        <h1>{t("onboarding.title")}</h1>
        <p>{t("onboarding.sub")}</p>
        <div className="row" style={{ justifyContent: "center" }}>
          {onStart && (
            <Button variant="primary" disabled={!ready} onClick={onStart}>
              {t("onboarding.choose_app")}
            </Button>
          )}
          <Button variant="ghost" onClick={refresh}>
            {t("onboarding.recheck")}
          </Button>
        </div>
        {MAC && checked && !known && (
          <p className="hint">{t("onboarding.engine_unreachable")}</p>
        )}
        {!permissionsReady && checked && known && (
          <p className="hint">{t("onboarding.grant_below")}</p>
        )}
        {permissionsReady && !videoReady && (
          <p className="hint">
            {videoBusy
              ? t("onboarding.video_preparing_hint")
              : t("onboarding.video_attention_hint")}
          </p>
        )}
      </div>

      <div className="grid grid-2">
        {MAC && (
          <Card>
            <CardHead
              title={t("onboarding.perms.title")}
              sub={t("onboarding.perms.sub")}
            />
            <div className="stack">
              <div className="row">
                <PermissionPill granted={perms.screen_recording} known={known} />
                <span className="spacer" />
                <span>{t("onboarding.perms.screen_recording")}</span>
                <Button size="sm" onClick={() => openExternal(SCREEN_PANE)}>
                  {t("onboarding.perms.open_pane")}
                </Button>
              </div>
              <div className="row">
                {control.setup_mode === "legacy" ? (
                  <PermissionPill granted={perms.accessibility} known={known} />
                ) : (
                  <Pill tone="neutral">
                    {!known
                      ? t("onboarding.perms.unknown")
                      : perms.accessibility
                        ? t("onboarding.perms.check_target")
                        : t("onboarding.perms.not_confirmed")}
                  </Pill>
                )}
                <span className="spacer" />
                <span>{control.label}</span>
                <Button size="sm" onClick={() => openExternal(control.settings_url)}>
                  {t("onboarding.perms.open_settings")}
                </Button>
              </div>
              <p className="hint">{control.instructions}</p>
              <div className="row">
                <PermissionPill granted={perms.input_monitoring} known={known} />
                <span className="spacer" />
                <span>{t("onboarding.perms.input_monitoring")}</span>
                {known && !perms.input_monitoring && (
                  <Button
                    size="sm"
                    disabled={requestingInput}
                    onClick={() => void requestInputMonitoring()}
                  >
                    {requestingInput
                      ? t("onboarding.perms.requesting")
                      : t("onboarding.perms.request_access")}
                  </Button>
                )}
                <Button size="sm" onClick={() => openExternal(INPUT_PANE)}>
                  {t("onboarding.perms.open_pane")}
                </Button>
              </div>
            </div>
          </Card>
        )}

        <Card>
          <CardHead
            title={t("onboarding.video.title")}
            sub={t("onboarding.video.sub")}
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
                  ? t("onboarding.video.pill_ready")
                  : videoBusy
                    ? t("onboarding.video.pill_preparing")
                    : t("onboarding.video.pill_attention")}
              </Pill>
              <span className="spacer" />
              <span>
                {videoBusy
                  ? t("onboarding.video.status_preparing")
                  : videoReady
                    ? t("onboarding.video.status_ready")
                    : t("onboarding.video.status_not_ready")}
              </span>
              {!videoBusy && !videoReady && (
                <Button
                  size="sm"
                  onClick={() =>
                    void retryFfmpegRuntime().then(setVideoRuntime)
                  }
                >
                  {t("common.retry")}
                </Button>
              )}
            </div>
            {videoRuntime.detail && !videoReady && (
              <Callout tone="info">{videoRuntime.detail}</Callout>
            )}
            <p className="hint">{t("onboarding.video.local_hint")}</p>
          </div>
        </Card>

      </div>
    </div>
  );
}
