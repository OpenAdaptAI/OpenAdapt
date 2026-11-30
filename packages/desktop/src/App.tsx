// Product shell + routed screens.
//
// Three tabs carry the operator's whole day: Tasks (each task's one next
// step), Needs you (one inbox for every stop), and Results (what got done and
// checked). Settings and every expert tool sit behind the gear menu, so no
// engine capability is removed; it is one click deeper.
import { useCallback, useEffect, useRef, useState } from "react";
import {
  CMD,
  EVT,
  engineInvoke,
  engineTry,
  onEngineEvent,
  onShadowPauseToggleRequested,
  onShadowSettingsRequested,
  sidecarRunning,
} from "./lib/engine";
import type {
  AuthStatus,
  ExecutionTarget,
  FirstWorkflowState,
  FirstWorkflowStateResponse,
  NeedsAttention,
  SyncState,
  Workflow,
} from "./lib/types";
import { Button, StatusDot, Pill } from "./ui/primitives";
import { GearMenu, PageHead } from "./ui/simple";
import { Login } from "./screens/Login";
import { Onboarding } from "./screens/Onboarding";
import { Welcome } from "./screens/Welcome";
import { UpdateNotice, UsageStatsPrompt } from "./ui/PrivacyNotices";
import { Tasks } from "./screens/Tasks";
import { NeedsYou } from "./screens/NeedsYou";
import { Stops } from "./screens/Stops";
import { Results } from "./screens/Results";
import { CheckIt } from "./screens/CheckIt";
import { RunIt } from "./screens/RunIt";
import { Sample } from "./screens/Sample";
import { Advanced } from "./screens/Advanced";
import { WorkflowLibrary } from "./screens/WorkflowLibrary";
import { RecordReview } from "./screens/RecordReview";
import { WatchRun } from "./screens/WatchRun";
import { Teach } from "./screens/Teach";
import { Runner } from "./screens/Runner";
import { Settings } from "./screens/Settings";
import { DecisionPortal } from "./screens/DecisionPortal";
import { deliverAttentionNotification } from "./lib/attentionNotification";
import { Qualification } from "./screens/Qualification";
import { clearLocalSession, rememberLocalSession } from "./localSession";
import { ItemApprovalDialog } from "./ui/ItemApproval";
import {
  PairingConfirm,
  PairingSwitch,
  type PairingPrompt,
  type PairingSwitchPrompt,
} from "./ui/PairingConfirm";
import {
  ShadowModeIndicator,
  ShadowPromptBanner,
  useShadowMode,
} from "./ui/ShadowMode";

type Route =
  | { name: "tasks" }
  | { name: "needs" }
  | { name: "stops" }
  | { name: "results" }
  | { name: "sample" }
  | { name: "check"; id: string; firstWorkflow?: boolean }
  | { name: "run"; id: string }
  | { name: "advanced" }
  | { name: "setup" }
  | { name: "library" }
  | {
      name: "record";
      firstWorkflow?: boolean;
      target?: ExecutionTarget;
      task?: string;
    }
  | {
      name: "qualify";
      id: string;
      firstWorkflow?: boolean;
      firstRunComplete?: boolean;
      target?: ExecutionTarget;
    }
  | {
      name: "watch";
      id: string;
      target?: ExecutionTarget;
      firstWorkflow?: boolean;
      firstRunComplete?: boolean;
      firstRunLocked?: boolean;
    }
  | { name: "teach"; id: string }
  | { name: "runner" }
  | { name: "portal" }
  | { name: "settings" };

type PairingState =
  | PairingPrompt
  | PairingSwitchPrompt
  | {
      status: "connecting" | "connected" | "declined" | "kept" | "error" | "idle";
      error?: string;
    };

const NAV: {
  route: "tasks" | "needs" | "results";
  label: string;
  shortcut: string;
}[] = [
  { route: "tasks", label: "Workflows", shortcut: "⌘1" },
  { route: "needs", label: "Needs you", shortcut: "⌘2" },
  { route: "results", label: "Results", shortcut: "⌘3" },
];

const LIFECYCLE_STAGES = [
  { step: "01", label: "Demonstrate", detail: "Capture once" },
  { step: "02", label: "Compile", detail: "$0.00 / run" },
  { step: "03", label: "Verify & heal", detail: "Deterministic" },
  { step: "04", label: "Signed receipt", detail: "Audit proof" },
] as const;

function NavIcon({ route }: { route: "tasks" | "needs" | "results" }) {
  const common = {
    width: 16,
    height: 16,
    viewBox: "0 0 16 16",
    fill: "none",
    stroke: "currentColor",
    strokeWidth: 1.5,
    strokeLinecap: "round" as const,
    strokeLinejoin: "round" as const,
    "aria-hidden": true,
    focusable: false,
  };
  if (route === "tasks") {
    return (
      <svg {...common}>
        <rect x="2.2" y="2.5" width="4.6" height="4.6" rx="1.2" />
        <rect x="9.2" y="2.5" width="4.6" height="4.6" rx="1.2" />
        <rect x="2.2" y="9.2" width="4.6" height="4.6" rx="1.2" />
        <rect x="9.2" y="9.2" width="4.6" height="4.6" rx="1.2" />
      </svg>
    );
  }
  if (route === "needs") {
    return (
      <svg {...common}>
        <path d="M2.5 9.2h3l1.1 1.8h2.8l1.1-1.8h3" />
        <path d="M3.6 3.5h8.8l1.1 5.7v3.1a1.2 1.2 0 0 1-1.2 1.2H3.7a1.2 1.2 0 0 1-1.2-1.2V9.2z" />
      </svg>
    );
  }
  return (
    <svg {...common}>
      <path d="M3.5 2.5h9a1 1 0 0 1 1 1v10l-2-1.2-1.75 1.2L8 12.3l-1.75 1.2-1.75-1.2-2 1.2v-10a1 1 0 0 1 1-1z" />
      <path d="M5.7 7.6l1.5 1.5 3.1-3.2" />
    </svg>
  );
}

function BrandMark() {
  // Official OpenAdapt mark (src-tauri/icons/brand/openadapt-mark.svg).
  return (
    <span className="brand-mark" aria-hidden="true">
      <svg width="18" height="18" viewBox="0 0 16 16" fill="none">
        <path
          fillRule="evenodd"
          clipRule="evenodd"
          d="M8.48024 4H12.4802L12.9802 4.5V6.53H13.5002L14.0002 7.03V8L13.5002 8.5H12.9802V11.5L12.4802 12H9.36024L6.86024 14.76L6.00024 14.4V12H3.50024L3.00024 11.36V8.5H2.50024L2.00024 8V7.03L2.50024 6.53H3.00024V4.36L3.53024 4H7.53024V2.86C7.37351 2.7766 7.24181 2.65299 7.14867 2.50184C7.05552 2.3507 7.00429 2.17749 7.00024 2C7.00024 1.73478 7.1056 1.48043 7.29314 1.29289C7.48067 1.10536 7.73503 1 8.00024 1C8.26546 1 8.51981 1.10536 8.70735 1.29289C8.89489 1.48043 9.00024 1.73478 9.00024 2C8.99203 2.17133 8.93988 2.33767 8.84882 2.48302C8.75775 2.62838 8.63083 2.74786 8.48024 2.83V4ZM12.0002 8V7.03V5H4.00024V7.03V8V10.86L6.50024 11H7.00024V13.19L8.80024 11.15L9.15024 11H12.0002V8ZM9.88026 8.51C9.50581 8.88537 9.02948 9.14266 8.51026 9.25V9.24C8.07712 9.32287 7.6303 9.29878 7.20858 9.16982C6.78686 9.04086 6.40298 8.81094 6.09026 8.5L5.39026 9.21C5.73086 9.54934 6.13531 9.81784 6.58026 10C7.03031 10.1878 7.5126 10.2863 8.00026 10.29C8.96702 10.2841 9.89308 9.90004 10.5803 9.22L9.88026 8.51ZM6.49023 6.5H5.49023V7.5H6.49023V6.5ZM9.49023 6.5H10.4902V7.5H9.49023V6.5Z"
          fill="currentColor"
        />
      </svg>
    </span>
  );
}

function routeBreadcrumb(route: Route): string {
  switch (route.name) {
    case "tasks":
      return "Workflows";
    case "needs":
      return "Needs you";
    case "stops":
      return "Needs you / Review stops";
    case "results":
      return "Results";
    case "sample":
      return "Sample run";
    case "check":
      return "Check workflow";
    case "run":
      return "Run workflow";
    case "advanced":
      return "Advanced";
    case "setup":
      return "Setup & permissions";
    case "library":
      return "All versions";
    case "record":
      return "Record & compile";
    case "qualify":
      return "Qualification";
    case "watch":
      return "Run inspection";
    case "teach":
      return "Teach a fix";
    case "runner":
      return "Local runner";
    case "portal":
      return "Phone portal";
    case "settings":
      return "Settings";
  }
}

/** Screens that belong under one of the three tabs, for the active marker. */
function tabFor(route: Route): "tasks" | "needs" | "results" | null {
  switch (route.name) {
    case "tasks":
    case "check":
    case "run":
    case "sample":
    case "record":
    case "watch":
    case "teach":
      return "tasks";
    case "needs":
    case "stops":
      return "needs";
    case "results":
      return "results";
    default:
      return null;
  }
}

export function routeForFirstWorkflow(
  state: FirstWorkflowState | null,
): Route | null {
  if (!state || state.stage === "complete") return null;
  if (state.stage === "record") {
    return {
      name: "record",
      firstWorkflow: true,
      target: state.target ?? undefined,
      task: state.task || undefined,
    };
  }
  if (
    (state.stage === "review" ||
      state.stage === "qualification" ||
      state.stage === "qualification_after_result") &&
    state.workflow_id
  ) {
    // The short Check it path replaces the read-only first run and the
    // review-only loop. Nothing has run yet at these stages.
    return { name: "check", id: state.workflow_id, firstWorkflow: true };
  }
  if (
    (state.stage === "executing" ||
      state.stage === "reconciliation" ||
      state.stage === "result") &&
    state.workflow_id
  ) {
    // A first run that started stays on its run screen: after an uncertain
    // run, a person checks the target before anything runs again.
    return {
      name: "watch",
      id: state.workflow_id,
      target: state.target ?? undefined,
      firstWorkflow: true,
      firstRunComplete: state.stage === "result",
      firstRunLocked:
        state.stage === "executing" || state.stage === "reconciliation",
    };
  }
  return null;
}

function DesktopBrand({ onOpen }: { onOpen?: () => void }) {
  const content = (
    <>
      <BrandMark />
      <span className="brand-wordmark">
        <span className="brand-open">Open</span>
        <span className="brand-adapt">Adapt</span>
      </span>
      <span className="brand-product">Desktop</span>
    </>
  );
  if (!onOpen) {
    return <div className="product-brand product-brand-static">{content}</div>;
  }
  return (
    <button
      aria-label="Open OpenAdapt Desktop workflows"
      className="product-brand"
      onClick={onOpen}
      type="button"
    >
      {content}
    </button>
  );
}

// Shown when the engine didn't answer the library question at start. An
// engine that didn't answer is not an empty library, so Desktop must not send
// someone with tasks back to first run, or claim anything about their setup.
function EngineOffline({ onRetry, busy }: { onRetry: () => void; busy: boolean }) {
  return (
    <div className="content simple">
      <PageHead
        title="Waiting for the local engine"
        sub="Desktop can't reach the OpenAdapt engine on this computer, so it can't show your workflows yet. It tries again when the engine starts. If this doesn't clear, quit and reopen OpenAdapt."
      />
      <div className="row">
        <Button variant="primary" disabled={busy} onClick={onRetry}>
          {busy ? "Trying…" : "Try again"}
        </Button>
      </div>
    </div>
  );
}

function DesktopEntryShell({ children }: { children: React.ReactNode }) {
  return (
    <div className="desktop-entry-shell">
      <header className="desktop-shell">
        <div className="desktop-shell-inner">
          <DesktopBrand />
        </div>
      </header>
      <main>{children}</main>
    </div>
  );
}

type AtRestStatus = {
  strict: boolean;
  unencrypted_writes: number;
  latest_purpose: string;
  ledger: string;
};

export default function App() {
  const [auth, setAuth] = useState<AuthStatus | null>(null);
  const [checkedAuth, setCheckedAuth] = useState(false);
  // null while the engine hasn't answered whether any task exists yet.
  const [onboarded, setOnboarded] = useState<boolean | null>(null);
  const onboardedRef = useRef<boolean | null>(null);
  onboardedRef.current = onboarded;
  const [entryRetrying, setEntryRetrying] = useState(false);
  const [showLogin, setShowLogin] = useState(false);
  const [route, setRoute] = useState<Route>({ name: "tasks" });
  // Shadow mode is off unless the person turned it on from Settings. While on,
  // the header and the tray both say so.
  const { status: shadow, togglePause: toggleShadowPause } = useShadowMode({ syncTray: true });
  useEffect(() => {
    const unlisten = onShadowPauseToggleRequested(() => void toggleShadowPause());
    return () => void unlisten.then((fn) => fn()).catch(() => {});
  }, [toggleShadowPause]);
  useEffect(() => {
    const unlisten = onShadowSettingsRequested(() => setRoute({ name: "settings" }));
    return () => void unlisten.then((fn) => fn()).catch(() => {});
  }, []);
  const [screenBusy, setScreenBusy] = useState(false);

  const [engineUp, setEngineUp] = useState(false);
  const [recording, setRecording] = useState(false);
  // Unknown until the engine reports it: never assume Cloud has a copy.
  const [sync, setSync] = useState<SyncState | null>(null);
  const [breaks, setBreaks] = useState(0);
  const [pairing, setPairing] = useState<PairingState | null>(null);
  const [authoring, setAuthoring] = useState<{
    status: string;
    client_display?: string;
    prompt?: string;
    error?: string;
    allowed?: boolean;
    coach_only?: boolean;
  } | null>(null);
  const [atRest, setAtRest] = useState<AtRestStatus | null>(null);
  const [authoringUrl, setAuthoringUrl] = useState("");
  const [firstRunPersistencePending, setFirstRunPersistencePending] =
    useState(false);
  const [firstWorkflowRunning, setFirstWorkflowRunning] = useState(false);
  const [workflowCompiling, setWorkflowCompiling] = useState(false);
  const [firstWorkflowState, setFirstWorkflowState] =
    useState<FirstWorkflowState | null>(null);
  const firstWorkflowStateRef = useRef<FirstWorkflowState | null>(null);
  const [firstWorkflowStageError, setFirstWorkflowStageError] = useState("");
  firstWorkflowStateRef.current = firstWorkflowState;

  async function saveFirstWorkflowStage(
    stage:
      | "record"
      | "review"
      | "qualification"
      | "qualification_after_result"
      | "complete",
    workflowId?: string,
  ): Promise<boolean> {
    setFirstWorkflowStageError("");
    const result = await engineTry<{
      ok: boolean;
      state?: FirstWorkflowState | null;
    }>(
      CMD.SET_FIRST_WORKFLOW_STAGE,
      {
        stage,
        ...(workflowId ? { workflow_id: workflowId } : {}),
      },
      { ok: false },
    );
    if (result.ok) {
      if ("state" in result) setFirstWorkflowState(result.state ?? null);
      return true;
    }
    setFirstWorkflowStageError(
      "Desktop couldn't save your place in setup. Check the local engine, then try again.",
    );
    return false;
  }

  async function refreshFirstWorkflowState(): Promise<FirstWorkflowState | null> {
    const result = await engineTry<FirstWorkflowStateResponse>(
      CMD.GET_FIRST_WORKFLOW_STATE,
      {},
      { ok: true, state: null },
    );
    setFirstWorkflowState(result.state);
    return result.state;
  }

  // Which entry screen to show: first run or the tasks. It needs a real
  // answer from the engine for both questions.
  async function loadEntry(): Promise<boolean> {
    const [wf, firstWorkflow] = await Promise.all([
      engineTry<Workflow[] | null>(CMD.GET_WORKFLOWS, {}, null),
      engineTry<FirstWorkflowStateResponse | null>(
        CMD.GET_FIRST_WORKFLOW_STATE,
        {},
        null,
      ),
    ]);
    if (!Array.isArray(wf) || !firstWorkflow) return false;
    // A person may have moved on while this was in flight.
    if (onboardedRef.current === true) return true;
    const resumedRoute = routeForFirstWorkflow(firstWorkflow.state);
    setFirstWorkflowState(firstWorkflow.state);
    setOnboarded(wf.length > 0 || resumedRoute !== null);
    if (resumedRoute) setRoute(resumedRoute);
    return true;
  }

  async function retryEntry() {
    if (onboardedRef.current !== null) return;
    setEntryRetrying(true);
    try {
      if (await loadEntry()) {
        // These were fallbacks too while the engine was down.
        setAuth(
          await engineTry<AuthStatus>(
            CMD.GET_AUTH_STATUS,
            {},
            { authenticated: false },
          ),
        );
        await refreshAttention();
        setSync(await engineTry<SyncState | null>(CMD.GET_SYNC_STATE, {}, null));
      }
    } finally {
      setEntryRetrying(false);
    }
  }

  // Bootstrap: auth status, sidecar liveness, and the status channels.
  // Authoring bind is optional — a missing status must not leave the shell
  // on Loading, or first-workflow navigation never mounts.
  useEffect(() => {
    (async () => {
      try {
        setEngineUp(await sidecarRunning());
        const a = await engineTry<AuthStatus>(
          CMD.GET_AUTH_STATUS,
          {},
          { authenticated: false },
        );
        setAuth(a);
        await loadEntry();
        const na = await engineTry<NeedsAttention>(
          CMD.GET_NEEDS_ATTENTION,
          {},
          { count: 0, open_halts: 0, failed_runs: 0 },
        );
        setBreaks(na.count);
        const ss = await engineTry<SyncState | null>(CMD.GET_SYNC_STATE, {}, sync);
        setSync(ss);
        const authoringStatus = await engineTry<{
          status: string;
          client_display?: string;
          prompt?: string;
          error?: string;
          allowed?: boolean;
          coach_only?: boolean;
        } | null>(CMD.AUTHORING_STATUS, {}, { status: "idle" });
        if (authoringStatus?.status && authoringStatus.status !== "idle") {
          setAuthoring(authoringStatus);
        }
        // A link opened at launch can be staged before this window listens.
        const pairingStatus = await engineTry<PairingState | null>(
          CMD.PAIRING_STATUS,
          {},
          { status: "idle" },
        );
        if (
          pairingStatus?.status === "pending_confirm" ||
          pairingStatus?.status === "pending_switch"
        ) {
          setPairing(pairingStatus);
        }
        setAtRest(
          await engineTry<AtRestStatus | null>(CMD.AT_REST_STATUS, {}, null),
        );
      } finally {
        setCheckedAuth(true);
      }
    })();

    const unsubs = [
      onEngineEvent(EVT.SIDECAR_STATE, (d: { running: boolean }) => {
        setEngineUp(!!d?.running);
        if (d?.running && onboardedRef.current === null) void retryEntry();
      }),
      onEngineEvent(EVT.STATUS_UPDATE, (s: { recording?: boolean }) =>
        setRecording(!!s?.recording),
      ),
      onEngineEvent(EVT.RECORDING_STARTED, () => setRecording(true)),
      onEngineEvent(EVT.RECORDING_STOPPED, () => {
        setRecording(false);
        if (firstWorkflowStateRef.current?.stage === "record") {
          setWorkflowCompiling(true);
        }
      }),
      onEngineEvent(
        EVT.COMPILE_PROGRESS,
        (progress: { state?: string; bundle_id?: string }) => {
          if (progress.state === "compiling") {
            setWorkflowCompiling(true);
            return;
          }
          if (
            progress.state === "compiled" ||
            progress.state === "failed" ||
            progress.state === "review_failed"
          ) {
            setWorkflowCompiling(false);
          }
          if (progress.state === "compiled" && progress.bundle_id) {
            void refreshFirstWorkflowState().then((state) => {
              const resumed = routeForFirstWorkflow(state);
              if (resumed) setRoute(resumed);
            });
          }
        },
      ),
      onEngineEvent(EVT.SYNC_STATE, (s: SyncState) => setSync(s)),
      onEngineEvent(EVT.BREAK_COUNT, (d: { count: number }) =>
        setBreaks(d?.count ?? 0),
      ),
      // Generic only: the payload is re-derived from the count before any
      // operating-system notification is shown (see attentionNotification.ts).
      onEngineEvent(EVT.ATTENTION_NOTIFICATION, (payload: unknown) => {
        void deliverAttentionNotification(payload);
      }),
      onEngineEvent(EVT.PAIRING_STATE, (state: PairingState | null) => {
        setPairing(
          !state?.status ||
            state.status === "declined" ||
            state.status === "kept" ||
            state.status === "idle"
            ? null
            : state,
        );
        if (state?.status === "connected") {
          void engineTry<AuthStatus>(
            CMD.GET_AUTH_STATUS,
            {},
            { authenticated: false },
          ).then((next) => {
            setAuth(next);
            setCheckedAuth(true);
          });
        }
      }),
      onEngineEvent(
        EVT.AUTHORING_STATE,
        (state: {
          status: string;
          client_display?: string;
          prompt?: string;
          error?: string;
          allowed?: boolean;
          coach_only?: boolean;
        }) => {
          setAuthoring(state);
        },
      ),
    ];
    return () => unsubs.forEach((p) => p.then((u) => u()).catch(() => {}));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const pairingNotice = pairing?.status === "pending_confirm" ? (
    <PairingConfirm
      prompt={pairing}
      onAllow={(requestId) => {
        setPairing({ status: "connecting" });
        // The engine reports connected or the error on pairing_state. This
        // only covers an engine that never answered.
        engineInvoke(CMD.PAIRING_ALLOW, { request_id: requestId }).catch(
          (error: unknown) =>
            setPairing((current) =>
              current?.status === "connecting"
                ? { status: "error", error: String(error) }
                : current,
            ),
        );
      }}
      onDeny={() => {
        setPairing(null);
        void engineTry(CMD.PAIRING_DENY, {}, null);
      }}
    />
  ) : pairing?.status === "pending_switch" ? (
    <PairingSwitch
      prompt={pairing}
      onSwitch={(requestId) => {
        setPairing({ status: "connecting" });
        engineInvoke(CMD.PAIRING_SWITCH, { request_id: requestId }).catch(
          (error: unknown) =>
            setPairing((current) =>
              current?.status === "connecting"
                ? { status: "error", error: String(error) }
                : current,
            ),
        );
      }}
      onKeep={() => {
        setPairing(null);
        void engineTry(CMD.PAIRING_KEEP, {}, null);
      }}
    />
  ) : pairing &&
    (pairing.status === "connecting" ||
      pairing.status === "connected" ||
      pairing.status === "error") ? (
    <div
      className={`pairing-notice ${pairing.status}`}
      role={pairing.status === "error" ? "alert" : "status"}
    >
      <span>
        {pairing.status === "connecting" &&
          "Connecting this computer to your OpenAdapt Cloud workspace…"}
        {pairing.status === "connected" &&
          "Connected securely. The access credential is saved in this computer’s protected password storage."}
        {pairing.status === "error" &&
          (pairing.error || "The secure connection could not be completed.")}
      </span>
      {pairing.status !== "connecting" && (
        <button
          type="button"
          aria-label="Dismiss connection notice"
          onClick={() => setPairing(null)}
        >
          ×
        </button>
      )}
    </div>
  ) : null;
  // Flow records every write of patient data it can't encrypt yet; say so in
  // the window, not only on stderr (openadapt_desktop/at_rest_notice.py).
  const atRestNotice =
    atRest && atRest.unencrypted_writes > 0 ? (
      <div className="pairing-notice" role="status">
        <span>
          {`OpenAdapt stored ${atRest.unencrypted_writes === 1 ? "1 recording or run record" : `${atRest.unencrypted_writes} recordings or run records`} on this computer without encryption. Keep full-disk encryption on. The list is in ${atRest.ledger}.`}
        </span>
        <button
          type="button"
          aria-label="Dismiss unencrypted data notice"
          onClick={() => setAtRest(null)}
        >
          ×
        </button>
      </div>
    ) : null;
  const authoringNotice =
    authoring &&
    (authoring.status === "pending_allow" ||
      authoring.status === "replace_allow" ||
      authoring.status === "error" ||
      authoring.status === "bound") ? (
      <div
        className={`pairing-notice ${authoring.status === "error" ? "error" : ""}`}
        role={authoring.status === "error" ? "alert" : "status"}
      >
        <span>
          {authoring.status === "error"
            ? authoring.error || "The authoring bind could not be completed."
            : authoring.status === "bound"
              ? authoring.coach_only
                ? `This job is coach-only on this window. ${authoring.client_display || "Your assistant"} can suggest; you click.`
                : authoring.allowed
                  ? "Pin the browser URL or use this window. OpenAdapt doesn't send window titles to your assistant."
                  : `This computer is bound. Pin the window, then Allow ${authoring.client_display || "your assistant"} to drive this job.`
              : authoring.prompt ||
                (authoring.status === "replace_allow"
                  ? `A different ${authoring.client_display || "assistant"} account is asking. Allow it to replace the current one?`
                  : `Allow ${authoring.client_display || "your assistant"} to drive this job`)}
        </span>
        {(authoring.status === "pending_allow" ||
          authoring.status === "replace_allow") && (
          <span className="allow-actions">
            <button
              type="button"
              onClick={() => {
                void engineTry(
                  CMD.AUTHORING_ALLOW,
                  { replace: authoring.status === "replace_allow" },
                  {},
                ).then(() =>
                  engineTry(
                    CMD.AUTHORING_STATUS,
                    {},
                    { status: "bound", allowed: true },
                  ).then((next) => setAuthoring(next)),
                );
              }}
            >
              Allow
            </button>
            <button
              type="button"
              onClick={() => {
                void engineTry(CMD.AUTHORING_DENY, {}, {}).then(() =>
                  engineTry(
                    CMD.AUTHORING_STATUS,
                    {},
                    { status: "bound", allowed: false },
                  ).then((next) => setAuthoring(next)),
                );
              }}
            >
              Not now
            </button>
          </span>
        )}
        {authoring.status === "bound" && (
          <span className="allow-actions">
            <input
              aria-label="Playwright URL"
              onChange={(event) => setAuthoringUrl(event.target.value)}
              placeholder="https://"
              type="url"
              value={authoringUrl}
            />
            <button
              type="button"
              onClick={() => {
                void engineTry(
                  CMD.AUTHORING_PIN_TARGET,
                  { backend: "web", url: authoringUrl },
                  {},
                ).then((next) =>
                  setAuthoring((current) =>
                    current
                      ? {
                          ...current,
                          coach_only:
                            typeof next === "object" &&
                            next !== null &&
                            "coach_only" in next
                              ? Boolean(
                                  (next as { coach_only?: boolean }).coach_only,
                                )
                              : current.coach_only,
                        }
                      : current,
                  ),
                );
              }}
            >
              Pin browser
            </button>
            <button
              type="button"
              onClick={() => {
                void engineTry(
                  CMD.AUTHORING_PIN_TARGET,
                  { use_frontmost: true },
                  {},
                ).then((next) =>
                  setAuthoring((current) =>
                    current
                      ? {
                          ...current,
                          coach_only:
                            typeof next === "object" &&
                            next !== null &&
                            "coach_only" in next
                              ? Boolean(
                                  (next as { coach_only?: boolean }).coach_only,
                                )
                              : true,
                        }
                      : current,
                  ),
                );
              }}
            >
              Use this window
            </button>
          </span>
        )}
        {authoring.status === "error" && (
          <button
            type="button"
            aria-label="Dismiss authoring notice"
            onClick={() => setAuthoring(null)}
          >
            ×
          </button>
        )}
      </div>
    ) : null;
  const firstWorkflowStageNotice = firstWorkflowStageError ? (
    <div className="pairing-notice error" role="alert">
      <span>{firstWorkflowStageError}</span>
      <button
        type="button"
        aria-label="Dismiss setup notice"
        onClick={() => setFirstWorkflowStageError("")}
      >
        ×
      </button>
    </div>
  ) : null;

  // A first workflow leaves the read-only first-run path when it opens Check
  // it. That path is only left before anything ran; a run that started stays
  // on its own screen until a person has checked the target.
  const leaveFirstWorkflowPath = useCallback(
    async (workflowId: string): Promise<boolean> => {
      const current = firstWorkflowStateRef.current;
      if (!current || current.workflow_id !== workflowId) return true;
      if (current.stage === "complete") return true;
      if (current.stage === "executing" || current.stage === "reconciliation") {
        return false;
      }
      if (current.stage === "result") {
        if (!(await saveFirstWorkflowStage("qualification_after_result", workflowId))) {
          return false;
        }
      }
      return saveFirstWorkflowStage("complete", workflowId);
    },
    // saveFirstWorkflowStage only reads setters and the engine.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [],
  );

  useEffect(() => {
    if (route.name !== "check" || !route.firstWorkflow) return;
    void leaveFirstWorkflowPath(route.id).then((left) => {
      if (left) {
        setRoute({ name: "check", id: route.id });
        return;
      }
      const resumed = routeForFirstWorkflow(firstWorkflowStateRef.current);
      setRoute(resumed && resumed.name === "watch" ? resumed : { name: "tasks" });
    });
  }, [route, leaveFirstWorkflowPath]);

  async function openCheck(workflowId: string) {
    const current = firstWorkflowState;
    if (
      current?.workflow_id === workflowId &&
      (current.stage === "executing" || current.stage === "reconciliation")
    ) {
      const resumed = routeForFirstWorkflow(current);
      if (resumed) setRoute(resumed);
      return;
    }
    setRoute({ name: "check", id: workflowId, firstWorkflow: true });
  }

  async function startFirstTask() {
    rememberLocalSession();
    const current = firstWorkflowStateRef.current;
    if (current?.stage === "executing" || current?.stage === "reconciliation") {
      // An uncertain run keeps its lock: check its target first.
      const resumed = routeForFirstWorkflow(current);
      if (resumed) setRoute(resumed);
      setFirstWorkflowStageError(
        "Check the target of your last run before you record another workflow.",
      );
      return;
    }
    if (!(await saveFirstWorkflowStage("record"))) return;
    setOnboarded(true);
    setShowLogin(false);
    setRoute({ name: "record", firstWorkflow: true });
  }

  function openSample() {
    rememberLocalSession();
    setOnboarded(true);
    setShowLogin(false);
    setRoute({ name: "sample" });
  }

  async function refreshAttention() {
    const na = await engineTry<NeedsAttention>(
      CMD.GET_NEEDS_ATTENTION,
      {},
      { count: breaks, open_halts: 0, failed_runs: 0 },
    );
    setBreaks(na.count);
  }

  const navigationLocked =
    recording ||
    workflowCompiling ||
    firstWorkflowRunning ||
    firstRunPersistencePending ||
    screenBusy;

  useEffect(() => {
    if (!checkedAuth || showLogin || !onboarded || navigationLocked) return;
    function onKeyDown(event: KeyboardEvent) {
      if (!(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey) return;
      if (event.key === "1") {
        event.preventDefault();
        setRoute({ name: "tasks" });
      } else if (event.key === "2") {
        event.preventDefault();
        setRoute({ name: "needs" });
      } else if (event.key === "3") {
        event.preventDefault();
        setRoute({ name: "results" });
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [checkedAuth, showLogin, onboarded, navigationLocked]);

  if (!checkedAuth) {
    return (
      <>
        {pairingNotice}
        {authoringNotice}
        {atRestNotice}
        {firstWorkflowStageNotice}
        <DesktopEntryShell>
          <div className="center-stage"><span className="page-sub">Loading…</span></div>
        </DesktopEntryShell>
      </>
    );
  }

  if (showLogin) {
    return (
      <>
        {pairingNotice}
        {authoringNotice}
        {atRestNotice}
        {firstWorkflowStageNotice}
        <DesktopEntryShell>
          <Login
            onLocal={() => {
              rememberLocalSession();
              setShowLogin(false);
            }}
            onAuthed={(s) => {
              setAuth(s);
              setShowLogin(false);
            }}
          />
        </DesktopEntryShell>
      </>
    );
  }

  if (onboarded === null) {
    return (
      <>
        {pairingNotice}
        {authoringNotice}
        {atRestNotice}
        {firstWorkflowStageNotice}
        <DesktopEntryShell>
          <EngineOffline busy={entryRetrying} onRetry={() => void retryEntry()} />
        </DesktopEntryShell>
      </>
    );
  }

  // Nothing shown yet: the welcome screen. It needs no account and no
  // permission; Cloud sign-in is one click away on it.
  if (!onboarded) {
    return (
      <>
        {pairingNotice}
        {authoringNotice}
        {atRestNotice}
        {firstWorkflowStageNotice}
        <DesktopEntryShell>
          <Welcome
            onSample={openSample}
            onShow={() => void startFirstTask()}
            onConnectCloud={() => setShowLogin(true)}
          />
        </DesktopEntryShell>
      </>
    );
  }

  const navigationLockTitle = recording
    ? "Stop and save this recording before you leave."
    : workflowCompiling
      ? "Keep this screen open while OpenAdapt builds the workflow from your recording."
      : firstWorkflowRunning
        ? "Keep the run open until it stops."
        : firstRunPersistencePending
          ? "Save this first run before you leave the result."
          : screenBusy
            ? "Keep this screen open until OpenAdapt finishes."
            : undefined;
  const activeTab = tabFor(route);
  const cloudConnected = Boolean(auth?.authenticated);
  const syncTone =
    sync?.state === "synced"
      ? "ok"
      : sync?.state === "pushing"
        ? "run"
        : sync?.state === "paused"
          ? "warn"
          : "off";
  const syncLabel = sync?.state === "local" ? "Local only" : sync?.state;

  return (
    <>
      {pairingNotice}
      {authoringNotice}
      {atRestNotice}
      {firstWorkflowStageNotice}
      <UpdateNotice engineUp={engineUp} />
      <ItemApprovalDialog />
      <div className="app">
        <aside className="desktop-shell">
          <div className="desktop-shell-inner">
            <div className="desktop-shell-brand">
              <DesktopBrand
                onOpen={
                  navigationLocked
                    ? undefined
                    : () => setRoute({ name: "tasks" })
                }
              />
            </div>

            <nav className="desktop-nav" aria-label="Desktop navigation">
              {NAV.map((n) => (
                <button
                  aria-current={activeTab === n.route ? "page" : undefined}
                  className={`nav-item ${activeTab === n.route ? "active" : ""}`}
                  data-shortcut={n.route === "needs" && breaks > 0 ? undefined : n.shortcut}
                  disabled={navigationLocked}
                  title={navigationLockTitle}
                  key={n.route}
                  onClick={() => setRoute({ name: n.route } as Route)}
                  type="button"
                >
                  <span className="nav-icon">
                    <NavIcon route={n.route} />
                  </span>
                  <span className="nav-label">{n.label}</span>
                  {n.route === "needs" && breaks > 0 ? (
                    <Pill tone="warn">{breaks}</Pill>
                  ) : null}
                </button>
              ))}
            </nav>

            <section className="sidebar-lifecycle" aria-label="Execution lifecycle">
              <div className="sidebar-section-label">Runtime pipeline</div>
              <ol className="lifecycle-list">
                {LIFECYCLE_STAGES.map((stage) => (
                  <li key={stage.step}>
                    <span className="lifecycle-num tnum">{stage.step}</span>
                    <span className="lifecycle-name">{stage.label}</span>
                    <span className="lifecycle-meta tnum">{stage.detail}</span>
                  </li>
                ))}
              </ol>
              <div className="sidebar-provenance">
                <span className="prov-chip">compiled-plan</span>
                <span className="prov-chip">deterministic</span>
                <span className="prov-chip prov-chip-accent">Veto-4B-r6</span>
              </div>
            </section>

            <div className="desktop-shell-spacer" />

            <div className="sidebar-footer">
              <div className="desktop-status" aria-label="Desktop status">
                {!engineUp && (
                  <span title="The local OpenAdapt engine isn't running">
                    <StatusDot tone="off" />
                    <strong>Engine stopped</strong>
                  </span>
                )}
                {recording ? (
                  <span className="recording" title="OpenAdapt is recording your workflow">
                    <StatusDot tone="warn" />
                    <strong>Recording</strong>
                  </span>
                ) : null}
                <ShadowModeIndicator
                  status={shadow}
                  onTogglePause={() => void toggleShadowPause()}
                />
                {cloudConnected && sync && sync.state !== "synced" && (
                  <span title={`Cloud: ${syncLabel}`}>
                    <StatusDot tone={syncTone} />
                    <strong>{syncLabel}</strong>
                    {sync.queued ? <small>{sync.queued}</small> : null}
                  </span>
                )}
              </div>

              <GearMenu
                disabled={navigationLocked}
                title={navigationLockTitle}
                items={[
                  {
                    label: "Settings",
                    sub: "Account, privacy, updates",
                    onSelect: () => setRoute({ name: "settings" }),
                  },
                  {
                    label: "Advanced",
                    sub: "Exact checks, every version, runner, phone",
                    onSelect: () => setRoute({ name: "advanced" }),
                  },
                ]}
              />
            </div>
          </div>
        </aside>

        <div className="desktop-workspace">
          <div className="workspace-topbar">
            <div className="workspace-crumb">
              <span className="workspace-crumb-root">Workspace</span>
              <span className="workspace-crumb-sep" aria-hidden="true">/</span>
              <span className="workspace-crumb-current">{routeBreadcrumb(route)}</span>
            </div>
            <div className="workspace-topbar-meta">
              <span className="prov-badge">
                <span className="prov-badge-key">Agent</span>
                <span className="prov-badge-val mono">compiled-plan</span>
              </span>
              <span className="prov-badge">
                <span className="prov-badge-key">Verifier</span>
                <span className="prov-badge-val mono">deterministic · Veto-4B-r6</span>
              </span>
              <span className="prov-badge prov-badge-ok">
                <StatusDot tone={cloudConnected ? "ok" : "run"} />
                <span className="prov-badge-val">{cloudConnected ? "Synced" : "Local"}</span>
              </span>
            </div>
          </div>

          <main>
        <UsageStatsPrompt engineUp={engineUp} />
        <ShadowPromptBanner status={shadow} />
        {route.name === "tasks" && (
          <Tasks
            attention={breaks}
            onShow={() => void startFirstTask()}
            onSample={() => setRoute({ name: "sample" })}
            onCheck={(id) => void openCheck(id)}
            onRun={(id) => setRoute({ name: "run", id })}
            onNeedsYou={() => setRoute({ name: "needs" })}
            onWatch={(id) => {
              if (firstWorkflowState?.workflow_id === id) {
                const resumed = routeForFirstWorkflow(firstWorkflowState);
                if (resumed && resumed.name === "watch") {
                  setRoute(resumed);
                  return;
                }
              }
              setRoute({ name: "watch", id });
            }}
            onExactChecks={(id) => setRoute({ name: "qualify", id })}
            onTeach={(id) => setRoute({ name: "teach", id })}
          />
        )}
        {route.name === "needs" && (
          <NeedsYou
            onTeach={(id) => setRoute({ name: "teach", id })}
            onChanged={() => void refreshAttention()}
            onReviewStops={() => setRoute({ name: "stops" })}
          />
        )}
        {route.name === "stops" && (
          <Stops
            onDone={() => {
              void refreshAttention();
              setRoute({ name: "needs" });
            }}
          />
        )}
        {route.name === "results" && (
          <Results onNeedsYou={() => setRoute({ name: "needs" })} />
        )}
        {route.name === "sample" && (
          <Sample
            onShow={() => void startFirstTask()}
            onTasks={() => setRoute({ name: "tasks" })}
            onRunningChange={setScreenBusy}
          />
        )}
        {route.name === "check" && !route.firstWorkflow && (
          <CheckIt
            workflowId={route.id}
            onExactChecks={(id) => setRoute({ name: "qualify", id })}
            onRun={(id) => setRoute({ name: "run", id })}
          />
        )}
        {route.name === "check" && route.firstWorkflow && (
          <div className="content simple">
            <p className="simple-sub">Opening Check it…</p>
          </div>
        )}
        {route.name === "run" && (
          <RunIt
            workflowId={route.id}
            onCheck={(id) => void openCheck(id)}
            onNeedsYou={() => {
              void refreshAttention();
              setRoute({ name: "needs" });
            }}
            onResults={() => setRoute({ name: "results" })}
            onRunningChange={setScreenBusy}
          />
        )}
        {route.name === "advanced" && (
          <Advanced
            onExactChecks={(id) => setRoute({ name: "qualify", id })}
            onLibrary={() => setRoute({ name: "library" })}
            onRecord={() => setRoute({ name: "record" })}
            onRunner={() => setRoute({ name: "runner" })}
            onPhone={() => setRoute({ name: "portal" })}
            onSetup={() => setRoute({ name: "setup" })}
          />
        )}
        {route.name === "setup" && <Onboarding />}
        {route.name === "library" && (
          <WorkflowLibrary
            onQualify={(id) => setRoute({ name: "qualify", id })}
            onWatch={(id) => {
              if (firstWorkflowState?.workflow_id === id) {
                const resumed = routeForFirstWorkflow(firstWorkflowState);
                if (resumed && resumed.name === "watch") {
                  setRoute(resumed);
                  return;
                }
              }
              setRoute({ name: "watch", id });
            }}
            onTeach={(id) => setRoute({ name: "teach", id })}
            onRecord={() => setRoute({ name: "record" })}
          />
        )}
        {route.name === "qualify" && (
          <Qualification
            workflowId={route.id}
            onBack={() => setRoute({ name: "tasks" })}
            onOpenWorkflow={(id) => setRoute({ name: "qualify", id })}
          />
        )}
        {route.name === "record" && (
          <RecordReview
            firstWorkflow={route.firstWorkflow}
            initialTarget={route.target}
            initialTask={route.task}
            onCompiled={(id) => {
              if (!route.firstWorkflow) {
                void openCheck(id);
                return;
              }
              void refreshFirstWorkflowState().then((state) => {
                const resumed = routeForFirstWorkflow(state);
                setRoute(resumed ?? { name: "check", id, firstWorkflow: true });
              });
            }}
          />
        )}
        {route.name === "watch" && (
          <WatchRun
            workflowId={route.id}
            initialTarget={route.target}
            firstWorkflow={route.firstWorkflow}
            firstRunComplete={route.firstRunComplete}
            firstRunLocked={route.firstRunLocked}
            onPersistencePendingChange={setFirstRunPersistencePending}
            onRunningChange={setFirstWorkflowRunning}
            onFirstWorkflowStateChange={() => {
              void refreshFirstWorkflowState().then((state) => {
                const resumed = routeForFirstWorkflow(state);
                if (resumed) setRoute(resumed);
              });
            }}
            onReconcile={async (id) => {
              if (!(await saveFirstWorkflowStage("review", id))) return;
              setRoute({ name: "check", id, firstWorkflow: true });
            }}
            onQualify={(id) => void openCheck(id)}
            onTeach={(id) => setRoute({ name: "teach", id })}
          />
        )}
        {route.name === "teach" && (
          <Teach
            workflowId={route.id}
            onDone={() => setRoute({ name: "tasks" })}
          />
        )}
        {route.name === "runner" && <Runner />}
        {route.name === "portal" && <DecisionPortal />}
        {route.name === "settings" && (
          <Settings
            auth={auth ?? { authenticated: false }}
            onConnectCloud={() => {
              clearLocalSession();
              setShowLogin(true);
            }}
            onSignedOut={() => setAuth({ authenticated: false })}
          />
        )}
        </main>
        </div>
      </div>
    </>
  );
}
