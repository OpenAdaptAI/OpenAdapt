// Record & review — drive a recording, then review + compile it.
// Recording state comes from the engine via events + get_status; after stop the
// capture can be scrubbed (PHI gate) and compiled into a workflow.
import { useEffect, useId, useRef, useState } from "react";
import { useT } from "../i18n/context";
import { t as coreT, getActiveLocale } from "../i18n/core";
import { CMD, engineInvoke, engineTry, onEngineEvent, EVT } from "../lib/engine";
import type {
  BrowserRuntimeStatus,
  CapabilityReport,
  EngineStatus,
  ExecutionTarget,
  PresentationExportResult,
  PresentationExportStatus,
} from "../lib/types";
import { overlayPresentationEnabled } from "../overlay/preferences";
import { ExecutionTargetForm } from "../ui/ExecutionTargetForm";
import { Button, Card, CardHead, Callout, Field, Pill } from "../ui/primitives";

function fmt(secs?: number | null) {
  if (secs == null) return "0:00";
  const m = Math.floor(secs / 60);
  const s = Math.floor(secs % 60);
  return `${m}:${String(s).padStart(2, "0")}`;
}

type CompilePhase = "idle" | "compiling" | "failed";

interface CompileResult {
  ok: boolean;
  workflow_id?: string;
  error?: string;
  recording_retained?: boolean;
}

interface RecordingResult {
  capture_id?: string;
  compile?: CompileResult;
}

interface CompileProgress {
  capture_id?: string;
  state: "compiling" | "compiled" | "failed" | "review_failed";
  bundle_id?: string;
  error?: string;
  recording_retained?: boolean;
}

function firstTargetIssue(target: ExecutionTarget): string | null {
  const locale = getActiveLocale();
  const tr = (key: string) => coreT(key, undefined, { locale });
  switch (target.backend) {
    case "web":
      if (!target.url?.trim()) {
        return tr("record.issue.web_url_missing");
      }
      try {
        const url = new URL(target.url);
        return url.protocol === "http:" || url.protocol === "https:"
          ? null
          : tr("record.issue.web_url_invalid");
      } catch {
        return tr("record.issue.web_url_invalid");
      }
    case "windows":
      return target.agent_url?.trim()
        ? null
        : tr("record.issue.windows_missing");
    case "macos":
      return target.macos_app?.trim()
        ? null
        : tr("record.issue.macos_missing");
    case "linux":
      if (!target.linux_app?.trim()) {
        return tr("record.issue.linux_app_missing");
      }
      return target.linux_window_title?.trim()
        ? null
        : tr("record.issue.linux_title_missing");
    case "rdp":
      return target.rdp_host?.trim() || target.rdp_window?.trim()
        ? null
        : tr("record.issue.rdp_missing");
    case "citrix":
      return target.rdp_readiness_text?.trim()
        ? null
        : tr("record.issue.citrix_missing");
  }
}

function firstCapabilityIssue(
  target: ExecutionTarget,
  capabilities: CapabilityReport | null,
  loaded: boolean,
): string | null {
  const locale = getActiveLocale();
  const tr = (key: string) => coreT(key, undefined, { locale });
  if (!loaded) return tr("record.cap.checking");
  const capability = capabilities?.surfaces?.[target.backend];
  if (!capability) {
    return tr("record.cap.check_failed");
  }
  if (capability.state === "available") return null;
  const detailKey = capability.reason_key ?? capability.detail_key;
  const detailParams = capability.reason_params ?? capability.detail_params ?? undefined;
  const detailText =
    detailKey && coreT(detailKey, detailParams, { locale }) !== detailKey
      ? coreT(detailKey, detailParams, { locale })
      : capability.detail;
  const remKey = capability.remediation_key;
  const remText =
    remKey && coreT(remKey, capability.remediation_params ?? undefined, { locale }) !== remKey
      ? coreT(remKey, capability.remediation_params ?? undefined, { locale })
      : capability.remediation;
  return (
    [detailText, remText].filter(Boolean).join(" ") ||
    tr("record.cap.not_ready")
  );
}

export function RecordReview({
  onCompiled,
  firstWorkflow = false,
  initialTarget,
  initialTask = "",
}: {
  onCompiled: (id: string, target: ExecutionTarget) => void;
  firstWorkflow?: boolean;
  initialTarget?: ExecutionTarget;
  initialTask?: string;
}) {
  const { t } = useT();
  const [status, setStatus] = useState<EngineStatus>({
    recording: false,
    paused: false,
    duration_secs: 0,
    capture_id: null,
    controls: { pause: false, resume: false, stop: false },
  });
  const [lastCapture, setLastCapture] = useState<string | null>(null);
  const [phase, setPhase] = useState<CompilePhase>("idle");
  const [compileError, setCompileError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [target, setTarget] = useState<ExecutionTarget>(
    initialTarget ?? { backend: "web" },
  );
  const [task, setTask] = useState(initialTask);
  const [capabilities, setCapabilities] = useState<CapabilityReport | null>(null);
  const [capabilitiesLoaded, setCapabilitiesLoaded] = useState(!firstWorkflow);
  const [recordingError, setRecordingError] = useState<string | null>(null);
  const [runtime, setRuntime] = useState<BrowserRuntimeStatus | null>(null);
  const [presentationStatus, setPresentationStatus] =
    useState<PresentationExportStatus | null>(null);
  const [presentationResult, setPresentationResult] =
    useState<PresentationExportResult | null>(null);
  const [presentationError, setPresentationError] = useState<string | null>(null);
  const [exportingPresentation, setExportingPresentation] = useState(false);
  const fieldPrefix = useId();
  const targetRef = useRef(target);
  const onCompiledRef = useRef(onCompiled);
  const openedWorkflowRef = useRef<string | null>(null);
  const capabilityGenerationRef = useRef(0);
  targetRef.current = target;
  onCompiledRef.current = onCompiled;

  function openCompiledWorkflow(workflowId: string) {
    if (openedWorkflowRef.current === workflowId) return;
    openedWorkflowRef.current = workflowId;
    onCompiledRef.current(workflowId, targetRef.current);
  }

  async function refresh() {
    const s = await engineTry<EngineStatus>(CMD.GET_STATUS, {}, status);
    setStatus(s);
  }

  async function refreshCapabilities() {
    const generation = ++capabilityGenerationRef.current;
    setCapabilitiesLoaded(false);
    const next = await engineTry<CapabilityReport | null>(
      CMD.GET_CAPABILITIES,
      {},
      null,
    );
    if (generation !== capabilityGenerationRef.current) return;
    setCapabilities(next);
    setCapabilitiesLoaded(true);
  }

  useEffect(() => {
    if (!firstWorkflow) return;
    void refreshCapabilities();
    return () => {
      capabilityGenerationRef.current += 1;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [firstWorkflow]);

  useEffect(() => {
    void refresh();
    const unsubs = [
      onEngineEvent(EVT.STATUS_UPDATE, (s: EngineStatus) => setStatus(s)),
      onEngineEvent(EVT.RECORDING_STOPPED, (d: { capture_id?: string }) => {
        if (d?.capture_id) {
          setLastCapture(d.capture_id);
          setCompileError(null);
          setPhase("compiling");
        }
      }),
      onEngineEvent(EVT.COMPILE_PROGRESS, (next: CompileProgress) => {
        if (next.capture_id) setLastCapture(next.capture_id);
        if (next.state === "compiling") {
          setCompileError(null);
          setPhase("compiling");
        } else if (next.state === "failed" || next.state === "review_failed") {
          setCompileError(
            next.error || t("record.error.compile_failed"),
          );
          setPhase("failed");
        } else if (next.bundle_id) {
          openCompiledWorkflow(next.bundle_id);
        }
      }),
      onEngineEvent(EVT.BROWSER_RUNTIME, (next: BrowserRuntimeStatus) => {
        if (next.workflow_id === "recording") setRuntime(next);
      }),
      onEngineEvent(EVT.RECORDING_ERROR, (next: { error?: string }) => {
        setRecordingError(
          next.error || t("record.error.start_failed"),
        );
        setBusy(false);
        void refresh();
      }),
    ];
    const timer = setInterval(refresh, 1000);
    return () => {
      clearInterval(timer);
      unsubs.forEach((p) => p.then((u) => u()).catch(() => {}));
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    setPresentationResult(null);
    setPresentationError(null);
    if (!lastCapture || !overlayPresentationEnabled()) {
      setPresentationStatus(null);
      return;
    }
    void engineTry<PresentationExportStatus>(
      CMD.GET_PRESENTATION_EXPORT_STATUS,
      { capture_id: lastCapture },
      { ready: false, reason: t("record.error.inspect_failed") },
    ).then(setPresentationStatus);
  }, [lastCapture]);

  async function start() {
    setBusy(true);
    setRecordingError(null);
    setRuntime(null);
    setLastCapture(null);
    setCompileError(null);
    setPhase("idle");
    openedWorkflowRef.current = null;
    try {
      const result = await engineInvoke<RecordingResult>(CMD.START_RECORDING, {
        target,
        ...(firstWorkflow ? { first_workflow: true } : {}),
        ...(task.trim() ? { purpose: task.trim() } : {}),
      });
      applyCompileResult(result);
    } catch (error) {
      setRecordingError(
        error instanceof Error
          ? error.message
          : typeof error === "string"
            ? error
            : t("record.error.start_failed"),
      );
    } finally {
      setBusy(false);
    }
  }
  async function stop() {
    setBusy(true);
    try {
      const r = await engineInvoke<RecordingResult>(
        CMD.STOP_RECORDING,
        {},
      );
      if (r?.capture_id) setLastCapture(r.capture_id);
      applyCompileResult(r);
    } catch (error) {
      setRecordingError(
        error instanceof Error
          ? error.message
          : typeof error === "string"
            ? error
            : t("record.error.stop_failed"),
      );
    } finally {
      setBusy(false);
    }
  }

  function applyCompileResult(result: RecordingResult) {
    const compiled = result.compile;
    if (!compiled) return;
    if (compiled.ok && compiled.workflow_id) {
      openCompiledWorkflow(compiled.workflow_id);
      return;
    }
    setCompileError(
      compiled.error || t("record.error.compile_failed"),
    );
    setPhase("failed");
  }

  async function retryCompile() {
    if (!lastCapture) return;
    setPhase("compiling");
    setCompileError(null);
    try {
      const r = await engineInvoke<CompileResult>(
        CMD.COMPILE_RECORDING,
        { capture_id: lastCapture },
      );
      if (r.ok && r.workflow_id) {
        openCompiledWorkflow(r.workflow_id);
      } else {
        setCompileError(
          r.error || t("record.error.compile_failed"),
        );
        setPhase("failed");
      }
    } catch {
      setCompileError(t("record.error.compile_start_failed"));
      setPhase("failed");
    }
  }

  async function exportPresentation() {
    if (!lastCapture || !presentationStatus?.ready) return;
    setExportingPresentation(true);
    setPresentationError(null);
    try {
      const result = await engineInvoke<PresentationExportResult>(
        CMD.EXPORT_PRESENTATION_VIDEO,
        { capture_id: lastCapture },
      );
      setPresentationResult(result);
    } catch (error) {
      setPresentationError(String(error));
    } finally {
      setExportingPresentation(false);
    }
  }

  const recording = status.recording;
  const targetIssue = firstWorkflow ? firstTargetIssue(target) : null;
  const capabilityIssue = firstWorkflow
    ? firstCapabilityIssue(target, capabilities, capabilitiesLoaded)
    : null;
  const taskMissing = firstWorkflow && !task.trim();
  const firstWorkflowReady = !taskMissing && !targetIssue && !capabilityIssue;

  return (
    <div className="content">
      <div className="page-head">
        <div className="titles">
          <h1>
            {firstWorkflow
              ? t("record.title.first")
              : t("record.title.all_options")}
          </h1>
        </div>
      </div>

      {firstWorkflow && (
        <Callout title={t("record.first_callout.title")}>
          {t("record.first_callout.body")}
        </Callout>
      )}

      <Card>
        <CardHead
          title={
            firstWorkflow
              ? t("record.card.title_first")
              : t("record.card.title_default")
          }
          sub={
            firstWorkflow
              ? t("record.card.sub_first")
              : t("record.card.sub_default")
          }
        />
        <ExecutionTargetForm
          target={target}
          onChange={setTarget}
          idPrefix={`${fieldPrefix}-record-target`}
          disabled={recording || busy}
          capabilities={firstWorkflow ? capabilities : undefined}
          urlRequired={firstWorkflow}
        />
        {firstWorkflow && !targetIssue && capabilityIssue && (
          <Button
            size="sm"
            disabled={!capabilitiesLoaded}
            onClick={() => void refreshCapabilities()}
          >
            {capabilitiesLoaded ? t("record.cap.check_again") : t("settings.updates.checking_short")}
          </Button>
        )}
        <Field
          label={firstWorkflow ? t("record.task.label_first") : t("record.task.label_default")}
          hint={
            firstWorkflow
              ? t("record.task.hint_first")
              : t("record.task.hint_default")
          }
          htmlFor={`${fieldPrefix}-record-task`}
          hintId={`${fieldPrefix}-record-task-hint`}
        >
          <input
            id={`${fieldPrefix}-record-task`}
            className="input"
            value={task}
            disabled={recording || busy}
            aria-describedby={`${fieldPrefix}-record-task-hint`}
            onChange={(event) => setTask(event.target.value)}
            placeholder={
              firstWorkflow
                ? t("record.task.placeholder_first")
                : undefined
            }
          />
        </Field>
        {firstWorkflow && (taskMissing || targetIssue) && (
          <Callout tone="info" title={t("record.setup_callout.title")}>
            {taskMissing
              ? t("record.setup_callout.describe")
              : targetIssue}
          </Callout>
        )}
        {recordingError && (
          <div role="alert">
            <Callout tone="warn" title={t("record.error.attention_title")}>
              {recordingError}
              {!recording && (
                <div style={{ marginTop: "var(--space-3)" }}>
                  <Button size="sm" onClick={() => void start()}>
                    {t("record.try_again")}
                  </Button>
                </div>
              )}
            </Callout>
          </div>
        )}
        <p className="page-sub">{t("record.privacy_note")}</p>
        {target.backend === "web" && runtime && runtime.state !== "ready" && (
          <Callout
            tone={runtime.state === "error" ? "warn" : "info"}
            title={
              runtime.state === "installing"
                ? t("record.browser.preparing")
                : runtime.state === "error"
                  ? t("record.browser.attention")
                  : t("record.browser.checking")
            }
          >
            {runtime.detail}
          </Callout>
        )}

        <div className="row">
          {recording ? (
            <>
              {!status.paused && <span className="rec-dot" />}
              <strong>{t("app.status.recording")}</strong>
              {status.paused && <Pill tone="warn">{t("record.status.paused")}</Pill>}
            </>
          ) : (
            <>
              <span className="page-sub">{t("record.status.not_recording")}</span>
            </>
          )}
          <span className="spacer" />
          <span className="mono tnum">{fmt(status.duration_secs)}</span>
        </div>

        <div className="row" style={{ marginTop: "var(--space-5)" }}>
          {!recording ? (
            <Button
              variant="primary"
              disabled={busy || (firstWorkflow && !firstWorkflowReady)}
              onClick={start}
            >
              {firstWorkflow ? t("record.button.record_first") : t("record.button.start")}
            </Button>
          ) : (
            <>
              <Button
                variant="ghost"
                disabled={
                  busy ||
                  (status.paused
                    ? !status.controls?.resume
                    : !status.controls?.pause)
                }
                title={
                  status.paused
                    ? status.controls?.resume
                      ? undefined
                      : t("record.controls.resume_unavailable")
                    : status.controls?.pause
                      ? undefined
                      : t("record.controls.pause_unavailable")
                }
                onClick={() =>
                  engineInvoke(
                    status.paused ? CMD.RESUME_RECORDING : CMD.PAUSE_RECORDING,
                    {},
                  )
                }
              >
                {status.paused ? t("common.resume") : t("common.pause")}
              </Button>
              <Button
                variant="danger"
                disabled={busy || status.controls?.stop === false}
                onClick={stop}
              >
                {t("common.stop")}
              </Button>
            </>
          )}
        </div>
      </Card>

      {lastCapture && !recording && (
        <Card>
          <CardHead
            title={
              phase === "compiling"
                ? t("record.compile.title_compiling")
                : phase === "failed"
                  ? t("record.compile.title_failed")
                  : t("record.compile.title_saved")
            }
            sub={t("record.compile.capture_sub", { id: lastCapture })}
          />
          <div role="status" aria-live="polite">
            {phase === "compiling" && (
              <Callout tone="info" title={t("record.compile.callout_title")}>
                {t("record.compile.callout_body")}
              </Callout>
            )}
            {phase === "failed" && (
              <Callout tone="warn" title={t("record.compile.safe_title")}>
                {compileError}
              </Callout>
            )}
          </div>
          <Callout tone="info" title={t("record.upload_notice.title")}>
            {t("record.upload_notice.body")}
          </Callout>
          <div className="row" style={{ marginTop: "var(--space-4)" }}>
            <Button
              variant="primary"
              disabled={phase === "compiling"}
              onClick={retryCompile}
            >
              {phase === "compiling"
                ? t("record.compile.building")
                : phase === "failed"
                  ? t("record.compile.retry")
                  : t("record.compile.build")}
            </Button>
            <Button
              variant="ghost"
              onClick={() =>
                engineInvoke(CMD.SCRUB_CAPTURE, { capture_id: lastCapture })
              }
            >
              {t("record.scrub_button")}
            </Button>
            {presentationStatus?.ready && (
              <Button
                variant="ghost"
                disabled={exportingPresentation}
                onClick={exportPresentation}
              >
                {exportingPresentation
                  ? t("record.export.exporting")
                  : t("record.export.button")}
              </Button>
            )}
          </div>
          {presentationStatus && !presentationStatus.ready && (
            <p className="page-sub" style={{ marginTop: "var(--space-3)" }}>
              {t("record.export.not_ready")}
            </p>
          )}
          {presentationResult && (
            <Callout tone="info" title={t("record.export.done_title")}>
              {t("record.export.done_body", { path: presentationResult.path })}
            </Callout>
          )}
          {presentationError && (
            <Callout tone="warn" title={t("record.export.error_title")}>
              {presentationError}
            </Callout>
          )}
        </Card>
      )}
    </div>
  );
}
