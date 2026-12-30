// Engine bridge — the single place the frontend talks to the Python engine.
//
// Everything goes through the Tauri `engine_invoke(cmd, params)` command, which
// forwards to the frozen `openadapt-engine` sidecar over JSON-lines
// (see src-tauri/src/sidecar.rs). Engine events arrive as Tauri events named
// `engine://<event>`.
//
// CMD / EVT below are the SHARED WIRE CONTRACT. The engine (W1) implements these
// command handlers and emits these events; the tray (W3) mirrors the same names
// over its loopback socket (spec §3d). Keep this list authoritative.

import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import type { FfmpegRuntimeStatus } from "./types";

/** Commands the frontend sends to the engine (Tauri cmd === engine IPC cmd). */
export const CMD = {
  // recording lifecycle
  START_RECORDING: "start_recording",
  STOP_RECORDING: "stop_recording",
  PAUSE_RECORDING: "pause_recording",
  RESUME_RECORDING: "resume_recording",
  GET_STATUS: "get_status",
  // library / captures / workflows
  GET_WORKFLOWS: "get_workflows",
  GET_FIRST_WORKFLOW_STATE: "get_first_workflow_state",
  SET_FIRST_WORKFLOW_STAGE: "set_first_workflow_stage",
  GET_CAPTURES: "get_captures",
  GET_STORAGE_USAGE: "get_storage_usage",
  GET_PRESENTATION_EXPORT_STATUS: "get_presentation_export_status",
  EXPORT_PRESENTATION_VIDEO: "export_presentation_video",
  // the loop: compile -> replay/run -> teach
  COMPILE_RECORDING: "compile_recording",
  REPLAY_WORKFLOW: "replay_workflow",
  REPLAY_FIRST_WORKFLOW: "replay_first_workflow",
  RUN_WORKFLOW: "run_workflow",
  GET_RUN_REPORT: "get_run_report",
  RETRY_RUN_PERSISTENCE: "retry_run_persistence",
  TEACH_FIX: "teach_fix",
  TEACH_BRANCH: "teach_branch",
  // simple operator surface: items, the Needs-you inbox, Results, the sample
  GET_TASK_INPUTS: "get_task_inputs",
  RUN_ITEM: "run_item",
  LIST_ATTENTION_ITEMS: "list_attention_items",
  RESOLVE_ATTENTION_ITEM: "resolve_attention_item",
  GET_ATTENTION_SCREENSHOT: "get_attention_screenshot",
  GET_RESULTS_SUMMARY: "get_results_summary",
  // A person approves each save. While a run waits before a save, these read
  // and answer it (they're served while the run is still going).
  GET_ITEM_APPROVAL: "get_item_approval",
  ANSWER_ITEM_APPROVAL: "answer_item_approval",
  // The approver key that signs those answers (Touch ID on a Mac). Served
  // while a run waits, so a person can set it up from the approval screen.
  // The stop-review queue: every stop as one card (stop_queue.py).
  LIST_STOP_CARDS: "list_stop_cards",
  // Both answered while a run works: end it now, or ask to continue one.
  STOP_ITEM: "stop_item",
  RESUME_FROM_CHECKPOINT: "resume_from_checkpoint",
  // What a run on this computer can really do (runtime_capabilities.py).
  GET_RUNTIME_CAPABILITIES: "get_runtime_capabilities",
  ANSWER_STOP_CARDS: "answer_stop_cards",
  ANSWER_STOP_APPROVAL: "answer_stop_approval",
  GET_APPROVER_KEY: "get_approver_key",
  SET_UP_APPROVER_KEY: "set_up_approver_key",
  REMOVE_APPROVER_KEY: "remove_approver_key",
  // "Only ask a person about problems": read the switch and turn it off.
  // Turning it on happens in OpenAdapt Cloud, never here.
  GET_APPROVAL_MODE: "get_approval_mode",
  TURN_OFF_APPROVAL_MODE: "turn_off_approval_mode",
  RUN_SAMPLE: "run_sample",
  GET_QUALIFICATION: "get_qualification",
  EDIT_PROGRAM_SECTIONS: "edit_program_sections",
  // Check it pre-filled from the recording; answered by a person or their agent.
  GET_CHECK_SETUP: "get_check_setup",
  DRY_RUN_WORKFLOW: "dry_run_workflow",
  ANSWER_CHECK_SETUP: "answer_check_setup",
  INITIALIZE_QUALIFICATION: "initialize_qualification",
  PROPOSE_QUALIFICATION_FROM_DEMO: "propose_qualification_from_demo",
  SET_QUALIFICATION_RISK: "set_qualification_risk",
  ARM_QUALIFICATION_IDENTITY: "arm_qualification_identity",
  SET_QUALIFICATION_IDENTITY: "set_qualification_identity",
  BIND_QUALIFICATION_EFFECT: "bind_qualification_effect",
  SET_QUALIFICATION_EFFECT_VERIFICATION:
    "set_qualification_effect_verification",
  SET_QUALIFICATION_MINIMUM_EFFECT_TIER:
    "set_qualification_minimum_effect_tier",
  AUTHOR_QUALIFICATION_BUSINESS_DECISION:
    "author_qualification_business_decision",
  SET_QUALIFICATION_JUDGMENT_CASES: "set_qualification_judgment_cases",
  ADD_QUALIFICATION_CASE: "add_qualification_case",
  RUN_QUALIFICATION_CASE: "run_qualification_case",
  IMPORT_QUALIFICATION_RESULTS: "import_qualification_results",
  CERTIFY_QUALIFICATION: "certify_qualification",
  VERSION_QUALIFICATION_WORKFLOW: "version_qualification_workflow",
  SEAL_QUALIFICATION_WORKFLOW: "seal_qualification_workflow",
  EXPORT_QUALIFICATION_WORKFLOW: "export_qualification_workflow",
  DEPLOY_QUALIFICATION_WORKFLOW: "deploy_qualification_workflow",
  // cloud sync / push
  PUSH_WORKFLOW: "push_workflow",
  GET_SYNC_STATE: "get_sync_state",
  PAUSE_SYNC: "pause_sync",
  RESUME_SYNC: "resume_sync",
  GET_NEEDS_ATTENTION: "get_needs_attention",
  // auth (both providers live in the engine: engine.auth — spec §3a)
  LOGIN_BROWSER: "login_browser",
  LOGIN_PASTE: "login_paste",
  LOGOUT: "logout",
  GET_AUTH_STATUS: "get_auth_status",
  CLAIM_RUNNER_URI: "claim_runner_uri",
  // An openadapt://connect link only stages a request; Allow redeems it.
  PAIRING_STATUS: "pairing_status",
  PAIRING_ALLOW: "pairing_allow",
  PAIRING_SWITCH: "pairing_switch",
  PAIRING_KEEP: "pairing_keep",
  PAIRING_DENY: "pairing_deny",
  AUTHORING_ALLOW: "authoring_allow",
  AUTHORING_DENY: "authoring_deny",
  AUTHORING_STATUS: "authoring_status",
  AT_REST_STATUS: "at_rest_status",
  // Desktop-managed Chrome profiles a person opted in to (window only).
  CHROME_PROFILE_NOTICE: "chrome_profile_notice",
  CHROME_PROFILE_LIST: "chrome_profile_list",
  CHROME_PROFILE_CREATE: "chrome_profile_create",
  CHROME_PROFILE_ACKNOWLEDGE: "chrome_profile_acknowledge",
  CHROME_PROFILE_OPEN: "chrome_profile_open",
  CHROME_PROFILE_CLOSE: "chrome_profile_close",
  CHROME_PROFILE_REVOKE: "chrome_profile_revoke",
  AUTHORING_PIN_TARGET: "authoring_pin_target",
  // config / settings (lane, hosted host)
  GET_CONFIG: "get_config",
  SET_CONFIG: "set_config",
  // Usage stats and the update check (openadapt_desktop/privacy_settings.py).
  // Usage stats are on until SET_USAGE_STATS {share: false}, or a rule on this
  // computer, turns them off.
  GET_PRIVACY_SETTINGS: "get_privacy_settings",
  SET_USAGE_STATS: "set_usage_stats",
  GET_RECENT_TELEMETRY_EVENTS: "get_recent_telemetry_events",
  SUBSCRIBE_RELEASE_NOTES: "subscribe_release_notes",
  SET_UPDATE_CHECK: "set_update_check",
  // Which of its own screens the window showed, by fixed name. The engine
  // drops it unless usage stats are on (openadapt_desktop/telemetry_hooks.py).
  RECORD_WINDOW_EVENT: "record_window_event",
  // Returns the last result at once; a due (or forced) check answers with
  // the UPDATE_STATUS event.
  GET_UPDATE_STATUS: "get_update_status",
  // governed policy (Tier-2/3) resolved by the cloud control plane and fetched +
  // cached fail-closed by the engine (openadapt_desktop/policy.py, docs/POLICY_SYNC.md).
  // The desktop consumes it read-only; the canonical write path is the cloud API.
  GET_EFFECTIVE_POLICY: "get_effective_policy",
  // OS permissions (screen recording / accessibility / input monitoring)
  CHECK_PERMISSIONS: "check_permissions",
  REQUEST_INPUT_MONITORING: "request_input_monitoring",
  // capability-aware surface availability (openadapt_desktop/capabilities.py)
  GET_CAPABILITIES: "get_capabilities",
  // review / egress gate (existing engine surface)
  SCRUB_CAPTURE: "scrub_capture",
  APPROVE_REVIEW: "approve_review",
  DISMISS_REVIEW: "dismiss_review",
  GET_PENDING_REVIEWS: "get_pending_reviews",
  // hosted runner (strict register / poll / callback transport)
  RUNNER_STATUS: "runner_status",
  RUNNER_ENABLE: "runner_enable",
  RUNNER_DISABLE: "runner_disable",
  RUNNER_PAUSE: "runner_pause",
  RUNNER_RESUME: "runner_resume",
  // mobile attended-decision portal (openadapt_desktop/portal). Desktop owns lifecycle,
  // ingress posture, QR pairing, and generic notifications — never a decision.
  PORTAL_STATUS: "portal_status",
  PORTAL_START: "portal_start",
  PORTAL_STOP: "portal_stop",
  PORTAL_CREATE_PAIRING: "portal_create_pairing",
  PORTAL_PAIRING_STATUS: "portal_pairing_status",
  PORTAL_APPROVE_PAIRING: "portal_approve_pairing",
  PORTAL_CANCEL_PAIRING: "portal_cancel_pairing",
  PORTAL_DEVICES: "portal_devices",
  PORTAL_REVOKE_DEVICE: "portal_revoke_device",
  PORTAL_NOTIFICATION: "portal_notification",
  // Local demonstration coach. Payload is never an evidence frame.
  SET_COACH: "set_coach",
  GET_COACH: "get_coach",
  CLEAR_COACH: "clear_coach",
  // Shadow mode: off by default, local only. Turning it on needs the notice
  // hash and acknowledged=true. Turning it off deletes everything it kept.
  SHADOW_STATUS: "shadow_status",
  SHADOW_NOTICE: "shadow_notice",
  SHADOW_ENABLE: "shadow_enable",
  SHADOW_TURN_OFF: "shadow_turn_off",
  SHADOW_PAUSE: "shadow_pause",
  SHADOW_UNPAUSE: "shadow_unpause",
  SHADOW_PURGE_AND_DISABLE: "shadow_purge_and_disable",
  SHADOW_SET_WORK_DOMAINS: "shadow_set_work_domains",
  SHADOW_SET_BACKGROUND: "shadow_set_background",
  SHADOW_DECIDE: "shadow_decide",
  SHADOW_SCAN: "shadow_scan",
  // Outside-VDI host window discovery (Microsoft Windows App, mstsc, Citrix, Parallels)
  LIST_HOST_WINDOWS: "list_host_windows",
  // Local Ollama / BYO LLM triage settings & workflow auto-selection
  GET_TRIAGE_CONFIG: "get_triage_config",
  SET_TRIAGE_CONFIG: "set_triage_config",
  TEST_TRIAGE_CONNECTION: "test_triage_connection",
  AUTO_SELECT_WORKFLOW: "auto_select_workflow",
  // Hardware-aware local model recommendation & consented Ollama download
  DETECT_LOCAL_MODELS: "detect_local_models",
  START_MODEL_DOWNLOAD: "start_model_download",
  GET_MODEL_DOWNLOAD_STATUS: "get_model_download_status",
  CANCEL_MODEL_DOWNLOAD: "cancel_model_download",
  IMPORT_MODEL_CATALOG: "import_model_catalog",
  // Multi-signal enterprise call and meeting pause detection
  GET_CALL_DETECTION_CONFIG: "get_call_detection_config",
  SET_CALL_DETECTION_CONFIG: "set_call_detection_config",
  TEST_CALL_DETECTION: "test_call_detection",
  SET_PRESENCE_TOKEN: "set_presence_token",
  CLEAR_PRESENCE_TOKEN: "clear_presence_token",
  // Request workbench: vertical packs, separate workspaces, cited drafts, run
  // proposals and the receipt proof report
  LIST_VERTICAL_PACKS: "list_vertical_packs",
  LIST_WORKSPACES: "list_workspaces",
  CREATE_WORKSPACE: "create_workspace",
  SEED_WORKSPACE_SANDBOX: "seed_workspace_sandbox",
  UPSERT_WORKSPACE_KB_DOC: "upsert_workspace_kb_doc",
  LIST_WORKSPACE_KB_DOCS: "list_workspace_kb_docs",
  ANALYZE_WORK_REQUEST: "analyze_work_request",
  CREATE_WORK_PROPOSAL: "create_work_proposal",
  APPROVE_WORK_DRAFT: "approve_work_draft",
  EXPORT_RECEIPT_PROOF_REPORT: "export_receipt_proof_report",
  // Older names for the same commands
  LIST_MSP_CLIENTS: "list_msp_clients",
  CREATE_MSP_CLIENT: "create_msp_client",
  SEED_SYNTHETIC_TICKET_SANDBOX: "seed_synthetic_ticket_sandbox",
  UPSERT_CLIENT_KB_DOC: "upsert_client_kb_doc",
  LIST_CLIENT_KB_DOCS: "list_client_kb_docs",
  DRAFT_TICKET_RESPONSE: "draft_ticket_response",
  APPROVE_TICKET_DRAFT: "approve_ticket_draft",
  GET_CLIENT_EDIT_MEMORY: "get_client_edit_memory",
  EXPORT_MSP_MONTHLY_REPORT: "export_msp_monthly_report",
  // Shareable workflow packages, compatibility snapshots
  EXPORT_SHAREABLE_WORKFLOW_PACKAGE: "export_shareable_workflow_package",
  IMPORT_SHAREABLE_WORKFLOW_PACKAGE: "import_shareable_workflow_package",
  GET_COMPATIBILITY_SNAPSHOT: "get_compatibility_snapshot",
  // Context-scoped closed-schema discovery & vault-delegated auth (v2)
  GET_DISCOVERY_POLICY: "get_discovery_policy",
  SET_DISCOVERY_POLICY: "set_discovery_policy",
  PROBE_VDI_CAPTURE: "probe_vdi_capture",
  LIST_DISCOVERY_EVENTS: "list_discovery_events",
  MINE_DISCOVERY_WORKFLOWS: "mine_discovery_workflows",
  PURGE_DISCOVERY_LOG: "purge_discovery_log",
  LIST_SCOPE_CANDIDATES: "list_scope_candidates",
  APPROVE_SCOPE_CANDIDATE: "approve_scope_candidate",
  DENY_SCOPE_CANDIDATE: "deny_scope_candidate",
  REVOKE_SCOPE_APPROVAL: "revoke_scope_approval",
  BUILD_AUTH_DELEGATE: "build_auth_delegate",
  PROBE_AUTH_PROVIDER: "probe_auth_provider",
  RUN_AUTH_DELEGATE: "run_auth_delegate",
  // Requests from the person's agent. Each one only leaves a proposal.
  INVOKE_WORKFLOW: "invoke_workflow",
  PROPOSE_VOICE_COMMAND: "propose_voice_command",
  LIST_INTENT_PROPOSALS: "list_intent_proposals",
  DISMISS_INTENT_PROPOSAL: "dismiss_intent_proposal",
  // The step editor. An edit saves a new candidate, never the version it edits.
  PROPOSE_WORKFLOW_CLEANUP: "propose_workflow_cleanup",
  APPLY_WORKFLOW_PATCH: "apply_workflow_patch",
} as const;

/** Events the engine emits (delivered as Tauri events `engine://<name>`). */
export const EVT = {
  RECORDING_STARTED: "recording_started",
  RECORDING_STOPPED: "recording_stopped",
  RECORDING_ERROR: "recording_error",
  STATUS_UPDATE: "status_update",
  COMPILE_PROGRESS: "compile_progress",
  REPLAY_PROGRESS: "replay_progress",
  BROWSER_RUNTIME: "browser_runtime",
  LOG_LINE: "log_line",
  SYNC_STATE: "sync_state",
  BREAK_COUNT: "break_count",
  SIDECAR_STATE: "sidecar_state",
  PAIRING_STATE: "pairing_state",
  AUTHORING_STATE: "authoring_state",
  RUNNER_STATE: "runner_state",
  PORTAL_STATE: "portal_state",
  // Carries only {title, body, open_count, route}; see attentionNotification.ts.
  ATTENTION_NOTIFICATION: "attention_notification",
  // Local-only coach channel. Never persist this payload into evidence.
  COACH: "coach",
  // {state: "browser" | "running" | "done" | "failed", detail}
  SAMPLE_PROGRESS: "sample_progress",
  // {workflow_id, state: "watching" | "closed"}: a run that may stop before a
  // save for a person's approval started or ended. Never carries a value.
  ITEM_APPROVAL: "item_approval",
  // {workflow_id, question, answered_by}: a Check it question was answered,
  // in this window or by the person's agent over the local socket.
  CHECK_SETUP: "check_setup",
  // {proposal_id}: the person's agent left a proposal. Never carries a value.
  INTENT_PROPOSALS_CHANGED: "intent_proposals_changed",
  // Shadow mode status (see src/lib/shadowMode.ts). Never carries an event.
  SHADOW_STATE: "shadow_state",
  // {motif_id, count, title, body, actions}: generic text only.
  SHADOW_PROMPT: "shadow_prompt",
  // UpdateStatus: the result of a background update check.
  UPDATE_STATUS: "update_status",
} as const;

export type EngineEvent = (typeof EVT)[keyof typeof EVT];

/**
 * Invoke an engine command. Returns the engine's `data` payload.
 * Throws a string error if the sidecar is offline or the command failed — most
 * callers wrap this and degrade gracefully (the app renders without an engine).
 */
export async function engineInvoke<T = unknown>(
  cmd: string,
  params: Record<string, unknown> = {},
): Promise<T> {
  return invoke<T>("engine_invoke", { cmd, params });
}

/** Best-effort variant: returns `fallback` instead of throwing (offline-safe). */
export async function engineTry<T>(
  cmd: string,
  params: Record<string, unknown>,
  fallback: T,
): Promise<T> {
  try {
    return await engineInvoke<T>(cmd, params);
  } catch {
    return fallback;
  }
}

/** Is the engine sidecar process currently running? */
export async function sidecarRunning(): Promise<boolean> {
  try {
    return await invoke<boolean>("sidecar_status");
  } catch {
    return false;
  }
}

/**
 * Did this build register the updater plugin? Only a build with an update
 * feed does. False outside Tauri, and false if the shell can't say.
 */
export async function updaterAvailable(): Promise<boolean> {
  if (!inTauri()) return false;
  try {
    return (await invoke<boolean>("updater_available")) === true;
  } catch {
    return false;
  }
}

/** Show/hide the always-on-top control overlay without requesting focus. */
export async function setControlOverlayVisible(visible: boolean): Promise<void> {
  if (!inTauri()) return;
  await invoke("set_control_overlay_visible", { visible });
}

/**
 * Apply OS-level click-through and focus behavior for the overlay.
 * False is required throughout observation and actuation.
 */
export async function setControlOverlayInteractive(
  interactive: boolean,
): Promise<void> {
  if (!inTauri()) return;
  await invoke("set_control_overlay_interactive", { interactive });
}

/** Enforce capture exclusion before the native overlay is shown. */
export async function ensureControlOverlayCaptureExcluded(): Promise<void> {
  if (!inTauri()) return;
  await invoke("ensure_control_overlay_capture_excluded");
}

/** Compact card, taller pause card, or full-monitor click-through stage. */
export async function setControlOverlayLayout(
  layout: "compact" | "paused" | "stage",
): Promise<void> {
  if (!inTauri()) return;
  await invoke("set_control_overlay_layout", { layout });
}

/** Publish the post-composition preference; raw capture stays excluded. */
const FFMPEG_BROWSER_FALLBACK: FfmpegRuntimeStatus = {
  phase: "ready",
  source: "managed",
  runtime_version: "browser-preview",
  target: "browser-preview",
};

/** Status of the separately provisioned local video runtime. */
export async function ffmpegRuntimeStatus(): Promise<FfmpegRuntimeStatus> {
  if (!inTauri()) return FFMPEG_BROWSER_FALLBACK;
  try {
    return await invoke<FfmpegRuntimeStatus>("ffmpeg_status");
  } catch (error) {
    return {
      phase: "error",
      source: "managed",
      runtime_version: "unknown",
      target: "unknown",
      detail: String(error),
    };
  }
}

/** Retry automatic first-use runtime provisioning. */
export async function retryFfmpegRuntime(): Promise<FfmpegRuntimeStatus> {
  if (!inTauri()) return FFMPEG_BROWSER_FALLBACK;
  return invoke<FfmpegRuntimeStatus>("retry_ffmpeg_provisioning");
}

/** Subscribe to native runtime provisioning progress. */
export function onFfmpegRuntimeStatus(
  handler: (payload: FfmpegRuntimeStatus) => void,
): Promise<UnlistenFn> {
  if (!inTauri()) return Promise.resolve(() => {});
  return listen<FfmpegRuntimeStatus>("runtime://ffmpeg-status", (event) =>
    handler(event.payload),
  );
}

/** Open a URL in the system browser (login deep-link, cloud dashboard, panes). */
export async function openExternal(url: string): Promise<void> {
  if (!inTauri()) {
    window.open(url, "_blank");
    return;
  }
  await invoke("open_external", { url });
}

/**
 * Show whether shadow mode is on in the menu-bar tray. A no-op outside Tauri
 * or in a shell without the command.
 */
/** Update the tray's shadow line. `active` is null until the engine answers. */
export async function setShadowTrayStatus(
  active: boolean | null,
  paused = false,
): Promise<void> {
  if (!inTauri()) return;
  try {
    await invoke("set_shadow_tray_status", { active, paused });
  } catch {
    // An older shell has no shadow tray line. The window still shows it.
  }
}

/** The tray's "Shadow mode settings…" item. Returns an unlisten fn. */
export function onShadowSettingsRequested(handler: () => void): Promise<UnlistenFn> {
  if (!inTauri()) return Promise.resolve(() => {});
  return listen("tray://open-shadow-settings", () => handler());
}

/** The tray's "Pause shadow mode" / "Resume shadow mode" item. */
export function onShadowPauseToggleRequested(handler: () => void): Promise<UnlistenFn> {
  if (!inTauri()) return Promise.resolve(() => {});
  return listen("tray://toggle-shadow-pause", () => handler());
}

/** Subscribe to an engine event. Returns an unlisten fn. */
export function onEngineEvent<T = unknown>(
  event: EngineEvent,
  handler: (payload: T) => void,
): Promise<UnlistenFn> {
  return listen<T>(`engine://${event}`, (e) => handler(e.payload));
}

/** True when running inside a Tauri webview (vs. a plain browser dev preview). */
export function inTauri(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}
