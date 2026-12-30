// Shared frontend types mirroring the engine's IPC payloads (spec §3).

import type { EdgeKind, NodeKind } from "@openadapt/program-graph";
import type { PlainResultKey } from "./outcomes";

export type DeploymentLane = "cloud" | "byoc";
export type TargetBackend =
  | "web"
  | "windows"
  | "macos"
  | "linux"
  | "rdp"
  | "citrix";

export type RdpPreset = "windows_app" | "mstsc" | "citrix" | "parallels";

export interface HostWindowInfo {
  preset: string;
  window_id: string | number;
  pid?: number;
  owner: string;
  title: string;
  width?: number;
  height?: number;
}

export interface TriageConfigState {
  base_url: string;
  model: string;
  strict_local: boolean;
  scrub_remote: boolean;
  has_api_key: boolean;
  preset_urls?: Record<string, string>;
}

export interface TriageConnectionTestResult {
  ok: boolean;
  reachable: boolean;
  base_url: string;
  models: string[];
  error?: string | null;
}

/** One kind of work, such as IT support. It supplies the panel's labels. */
export interface VerticalPackInfo {
  pack_id: string;
  display_name: string;
  industry: string;
  request_noun: string;
  workspace_noun: string;
  kb_noun: string;
  scope_schema: { name: string; label: string; kind: string }[];
}

export interface RequestWorkspace {
  workspace_id: string;
  display_name: string;
  pack_id: string;
  kb_doc_count?: number;
  learned_rule_count?: number;
}

export interface SampleRequest {
  id: string;
  title: string;
  category: string;
  body: string;
}

export interface RequestDraft {
  draft_id: string;
  /** The workspace the draft was made in. Every later step uses this one. */
  workspace_id: string;
  generation_mode: "model" | "template_fallback";
  generation_note: string;
  category: string;
  client_reply: string;
  scope: Record<string, string>;
  outputs: {
    name: string;
    label: string;
    role: string;
    audience: "external" | "internal";
    value: string | string[];
  }[];
  citations: {
    chunk_id: string;
    source_file: string;
    heading: string;
    line_start: number;
    line_end: number;
    snippet: string;
  }[];
  flagged_instructions: string[];
  /** Addresses outside the workspace's domains, in plain words. */
  domain_warnings: string[];
  domain_check: "checked" | "not_set_up";
  matched_workflow_id: string | null;
  matched_workflow_name: string | null;
  match_mode: "model" | "keywords";
  match_reason: string;
  workflow_inputs: { name: string; type: string; required: boolean; choices: string[] }[];
  extracted_params: Record<string, string>;
}

export interface ProofReport {
  html_path: string;
  json_path: string;
  summary: {
    runs: {
      total: number;
      verified: number;
      evidence_conflicts: number;
      /** Null means it couldn't be measured, which is not zero. */
      call_pauses: number | null;
    };
    pauses_note: string;
    draft_activity: { drafts_generated: number; drafts_approved: number };
  };
}

export interface HostHardwareProfile {
  os_name: string;
  arch: string;
  ram_total_gb: number | null;
  ram_available_gb: number | null;
  ram_source: string;
  unified_memory: boolean;
  gpu_name: string | null;
  gpu_vram_gb: number | null;
  gpu_source: string;
  effective_accelerator_gb: number | null;
  disk_free_gb: number | null;
  disk_path: string;
  disk_source: string;
}

export interface LocalModelRecommendation {
  id: string;
  name: string;
  family: string;
  license: string;
  ollama_tag: string;
  download_gb: number;
  min_vram_gb: number;
  min_unified_ram_gb: number;
  min_cpu_ram_gb: number;
  context_tokens: number;
  capabilities: string[];
  summary: string;
  fit: "fits" | "tight" | "insufficient_memory" | "insufficient_disk";
  fit_reason: string;
  installed: boolean;
  recommended: boolean;
}

export interface ModelDownloadJobState {
  active: boolean;
  job_id: string | null;
  model_id: string | null;
  ollama_tag: string | null;
  status: string;
  completed_bytes: number;
  total_bytes: number;
  percent: number;
  configured: boolean;
  error?: string | null;
}

export interface LocalModelsDetectResult {
  ok: boolean;
  hardware: HostHardwareProfile;
  catalog_version: number;
  ollama_reachable: boolean;
  installed_models: string[];
  recommendations: LocalModelRecommendation[];
  download_job: ModelDownloadJobState;
}

/**
 * PHI-capable execution target staged in a private Flow deployment config.
 * Backend credentials and policy stay in the operator-owned deployment config
 * or its referenced environment.
 */
export interface ExecutionTarget {
  backend: TargetBackend;
  url?: string;
  /**
   * Web only: loopback DevTools address of the person's running, signed-in
   * Chromium. Runs attach to it and start from the screen it shows, so a task
   * recorded after sign-in starts signed in. No credential is stored.
   */
  browser_cdp_endpoint?: string;
  /** Web only: exact URL of the tab to use when several share the origin. */
  browser_page_url?: string;
  agent_url?: string;
  macos_app?: string;
  macos_window_title?: string;
  linux_app?: string;
  linux_window_title?: string;
  linux_allow_physical_input?: boolean;
  rdp_host?: string;
  rdp_window?: string;
  rdp_window_title?: string;
  rdp_readiness_text?: string;
  rdp_preset?: RdpPreset;
  session_id?: string;
  human_yield?: boolean;
  pause_on_call?: boolean;
}

/**
 * Capability-aware surface availability (openadapt_desktop/capabilities.py), schema
 * "openadapt-desktop.capability-report/v1". The engine's detection is the
 * single source of truth; the UI never claims "Available" without it.
 */
export type CapabilityState =
  | "available"
  | "driver_required"
  | "permission_required"
  | "unsupported_host";

export interface SurfaceCapability {
  state: CapabilityState;
  detail: string;
  remediation: string | null;
  driver: { name: string; version: string | null } | null;
}

/** A person, a call or another program interrupted the run (outcomes.py). */
export type InterruptedKind =
  | "human_yield"
  | "call_pause"
  | "manual_pause"
  | "emergency_stop"
  | "preempted";

export interface RuntimeCapability {
  available: boolean;
  /** In plain words, for the person. */
  reason: string;
}

/** What a run on this computer can really do (runtime_capabilities.py). */
export interface RuntimeCapabilityReport {
  schema: "openadapt-desktop.runtime-capabilities/v1";
  flow_version: string | null;
  platform: string;
  capabilities: Record<
    | "human_yield"
    | "call_presence_host_audio"
    | "call_presence_graph_zoom"
    | "pause_on_call"
    | "remote_window_presets"
    | "dry_run"
    | "checkpoint_resume",
    RuntimeCapability
  >;
}

export interface CapabilityReport {
  schema: string;
  generated_at: string;
  host: {
    os: string;
    os_version: string;
    arch: string;
    app_version: string;
  };
  surfaces: Partial<Record<TargetBackend, SurfaceCapability>>;
}

export type StepState =
  | "pending"
  | "running"
  | "verified"
  | "halted"
  | "attention"
  | "failed";

export interface AuthStatus {
  authenticated: boolean;
  kind?: "ingest_token";
  host?: string;
  org_id?: string | null;
}

export interface EngineStatus {
  recording: boolean;
  paused: boolean;
  duration_secs?: number | null;
  capture_id?: string | null;
  pause_prompt?: string | null;
  controls?: {
    pause: boolean;
    resume: boolean;
    stop: boolean;
  };
}

export interface Workflow {
  id: string;
  name: string;
  steps: number;
  updated_at?: string;
  last_run_state?: StepState;
  open_halts?: number;
  synced?: boolean;
  /** Plain result key of the last run, derived from its transaction outcome. */
  last_result?: PlainResultKey | null;
  /** Items of this task waiting for a person. */
  open_items?: number;
  /** Waiting items a person chose to fix by showing the step again. */
  teaching_items?: number;
  /** An open item's save may have gone through; more items wait for a check. */
  blocked?: boolean;
  /** new: not checked yet; checking: readiness test under way; ready: certified and sealed. */
  readiness?: "new" | "checking" | "ready";
  certified?: boolean;
  encrypted?: boolean;
  version?: number;
  capture_id?: string | null;
  /** What the person said the task does when they recorded it. */
  task?: string;
  /** Length of the person's own recording, the default manual baseline. */
  demo_seconds?: number | null;
}

/** One row of input values a task ran on, and what happened. Local only. */
export interface WorkItem {
  item_id: string;
  batch_id: string;
  workflow_id: string;
  position: number;
  /** Short local label from the item's first input. Can identify a record. */
  label: string;
  run_id?: string | null;
  status:
    | "queued"
    | "done"
    | "open"
    | "skipped"
    | "declined"
    | "done_by_person"
    | "confirmed_saved"
    | "retried"
    | "teaching";
  result: PlainResultKey | null;
  nothing_written: boolean;
  execution_outcome?: string | null;
  transaction_outcome?: string | null;
  halt_kind?:
    | "wrong_record"
    | "screen_changed"
    | "save_not_confirmed"
    | InterruptedKind
    | "other"
    | null;
  halt_step?: string;
  halt_reason?: string;
  expected?: string;
  observed?: string;
  /**
   * Fields the record check read differently from what was typed, for a
   * "Check the record" stop. Can identify a patient: local screen only.
   */
  field_diffs?: FieldDiff[];
  duration_s?: number | null;
  created_at?: string | null;
  finished_at?: string | null;
  resolved_at?: string | null;
  retry_of?: string | null;
  actions: AttentionAction[];
  /** Flow's approval-mode block for this item, as closed codes. */
  approval?: ItemApproval | null;
  /**
   * Flow saved this item with every check passed and no person, and both
   * post-run checks passed. Never true for an item a person approved or closed.
   */
  saved_without_person?: boolean;
}

/** One field the record check read differently from what was typed. */
export interface FieldDiff {
  field: string;
  typed: string;
  on_file: string;
}

/** Flow's per-item approval block, projected by openadapt_desktop/approval_mode.py. */
export interface ItemApproval {
  /**
   * False when Flow's own model rejected the block, or when Desktop's own
   * records didn't confirm a "no_person" decision. The item then needs a
   * person and never counts as saved without one.
   */
  validated: boolean;
  /** Why Desktop didn't accept "no_person" here (a closed code), if it didn't. */
  unconfirmed?:
    | "engine_without_switch"
    | "flow_rejected"
    | "checks_incomplete"
    | "not_verified"
    | "retry_or_repeat"
    | "caller_configuration"
    | "switch_not_on_here"
    | "switch_mismatch"
    | null;
  /** The switch the block was decided under (an opaque id), if any. */
  switch_id?: string | null;
  switch_record_sha256?: string | null;
  mode: "each_item" | "problems_only" | "not_gated" | null;
  decision:
    | "no_person"
    | "approval_required"
    | "stop_before_saving"
    | "problem"
    | "not_gated"
    | "approved"
    | "declined"
    | "unverified"
    | null;
  reason: string | null;
  needs_person: boolean;
  counts_toward_problems: boolean;
  switch_off_reason: OffReason | null;
  failed_check: { code: string; passed: boolean; detail: string } | null;
  post_checks: { verified: boolean; whole_run_clean: boolean };
  saves_without_person: number;
  /** Who decided each save, oldest first (absent from older engines). */
  approvers?: ItemApprover[];
}

/** One answer to a save: a person, or a delegate a person named in a signed grant. */
export interface ItemApprover {
  decision: "approved" | "declined";
  route: "desktop_run_it" | "decision_portal" | "local_cli" | "webhook" | "mcp" | "unknown";
  kind: "person" | "agent" | "rule" | "system" | "unknown";
  /** A Cloud user id for a signed-in person, or the delegate's opaque id. */
  id: string | null;
  /** sha256: of the person-signed grant a delegate acted under. */
  policy_ref: string | null;
  signed_in: boolean;
  /** False when the row doesn't hold together (a delegate without a grant, say). */
  verified: boolean;
}

/** Why "Only ask a person about problems" turned off (design 7.6). */
export type OffReason =
  | "uncertain_result"
  | "wrong_item_found"
  | "too_many_problems"
  | "screen_changed"
  | "record_check_lost"
  | "spot_checks_overdue"
  | "version_changed"
  | "environment_changed"
  | "admission_lost"
  | "setup_lapsed"
  | "turned_off";

/**
 * The switch for one task version, as this computer sees it.
 *
 * none: never turned on here. on: on, and this computer checks every item
 * before and after each save. waiting_for_cloud: on, but the last Cloud status
 * is stale, so items wait for a person. not_used_here: on in Cloud, but a piece
 * this computer needs is missing (see blockers). off: closed for good.
 */
export type SwitchState = "none" | "on" | "waiting_for_cloud" | "not_used_here" | "off";

export interface SwitchPerson {
  name: string;
  at: string;
  role?: "owner" | "admin";
}

export interface RequirementResult {
  code: "E1" | "E2" | "E3" | "E4" | "E5" | "E6" | "E7" | "E8";
  met: boolean;
  reason: string;
  checked_by: "software" | "person" | "software_and_person";
  step_ids?: string[];
}

export interface ApprovalModeState {
  ok: boolean;
  workflow_id: string;
  state: SwitchState;
  recorded_state?: SwitchState;
  /**
   * Whether the task card shows the switch at all. False until this computer
   * has a switch for the task (the design shows it only on runners with a
   * runner setup, which isn't built yet).
   */
  visible?: boolean;
  switch_id?: string | null;
  off_reason?: OffReason | null;
  off_at?: string | null;
  off_by_this_computer?: boolean;
  /** The step a screen-changed switch-off happened at, such as "click 'Save'". */
  off_step?: string;
  turned_on?: SwitchPerson | null;
  confirmed?: SwitchPerson | null;
  blockers: string[];
  can_turn_off?: boolean;
  cloud_url?: string | null;
  evidence?: {
    switch_id: string;
    record_sha256: string;
    bundle_digest: string;
    runner_id: string;
    verifiers: number;
    profile: string;
    log_intact: boolean;
    log_events: number;
    items_finished: number;
    items_without_person: number;
  } | null;
  requirements?: {
    available: boolean;
    reason?: string;
    source?: "this_computer";
    items: RequirementResult[];
  };
  error?: string;
}

/** One task's switch, as the inbox and Results list it. */
export interface SwitchSummary {
  workflow_id: string;
  task_name: string;
  state: SwitchState;
  off_reason: OffReason | null;
  off_at: string | null;
  off_by_this_computer: boolean;
  turned_on: SwitchPerson | null;
  off_step: string;
}

export type AttentionAction =
  | "retry"
  | "skip"
  | "decline"
  | "teach"
  | "confirmed_saved"
  | "retry_after_check"
  | "done_by_person"
  | "handled";

/** An inbox entry: a stopped item, or a stopped run that Cloud sent here. */
export interface AttentionItem extends Omit<WorkItem, "batch_id" | "position"> {
  source: "item" | "hosted";
  task_name: string;
  batch_id?: string;
  position?: number;
}

export interface AttentionScreenshot {
  ok: boolean;
  data_url?: string;
  width?: number;
  height?: number;
  focus?: { x: number; y: number } | null;
  step?: string;
}

export interface ResultCounts {
  done_checked: number;
  /** Of done_checked: saved with every check passed and no person. */
  saved_without_person?: number;
  needed_person: number;
  waiting: number;
  wrong_record_prevented: number;
  done_by_person: number;
  skipped: number;
  declined: number;
  items: number;
  baseline_seconds?: number | null;
  estimated_seconds_saved?: number | null;
}

export interface ResultsSummary {
  ok: boolean;
  total: ResultCounts;
  tasks: Record<string, ResultCounts>;
  names: Record<string, string>;
  recent: (WorkItem & { task_name: string })[];
  switches?: SwitchSummary[];
}

export interface TaskInputs {
  ok: boolean;
  workflow_id: string;
  inputs?: QualificationParameter[];
  target?: ExecutionTarget | null;
  /** Values Check it said stay the same; Run it fills them in. */
  fixed_values?: Record<string, string>;
  error?: string;
}

/** One answer to a Check it question, and who gave it. */
export interface CheckSetupAnswer {
  by: "person" | "agent";
  at: string;
  answer?: string;
  changes?: string[];
  read?: string;
  quiet_steps?: number;
}

/** The record check Check it learned from the reads in the recording. */
export interface LearnedRecordCheck {
  found: boolean;
  reason?: string;
  read?: string;
  checked?: string[];
  values_checked?: string[];
  fixed_fields?: Record<string, string>;
  idempotency_field?: string | null;
  binding?: Record<string, unknown>;
  effects?: Record<string, unknown>;
  fault_test?: {
    bad_saves: number;
    caught: number;
    caught_kinds: string[];
    missed_kinds: string[];
  };
}

/** Everything Check it can fill in from the recording (get_check_setup). */
export interface CheckSetup {
  ok: boolean;
  workflow_id: string;
  error?: string;
  record_check: LearnedRecordCheck;
  saving_steps: string[];
  quiet_steps: { write_requests: number; evidence: string; step_ids: string[] } | null;
  unproven_steps: string[];
  values: { name: string; example: unknown; changes: boolean; why: string }[];
  recordings: number;
  answers: { record_check?: CheckSetupAnswer; values?: CheckSetupAnswer };
  fixed_values: Record<string, string>;
}

export interface RunItemResponse {
  ok: boolean;
  item?: WorkItem;
  report?: RunReport;
  pre_action_refusal?: boolean;
  /** Nothing started and the proposal still waits: the record wasn't confirmed. */
  proposal_open?: boolean;
  error?: string;
}

export interface SampleRun {
  kind: "normal" | "save_dropped";
  result: PlainResultKey;
  nothing_written: boolean;
  execution_outcome?: string | null;
  transaction_outcome?: string | null;
  steps: { index: number; intent: string; ok: boolean; saves: boolean }[];
  right_record_checks: number;
  record_checks_confirmed: number;
  record_checks_failed: number;
  model_calls?: number | null;
  inputs: Record<string, string>;
  screen: AttentionScreenshot | null;
}

export interface SampleResponse {
  ok: boolean;
  seconds?: number;
  runs?: SampleRun[];
  error?: string;
}

export interface FirstWorkflowState {
  stage:
    | "record"
    | "review"
    | "executing"
    | "reconciliation"
    | "result"
    | "qualification"
    | "qualification_after_result"
    | "complete";
  capture_id?: string | null;
  workflow_id?: string | null;
  target?: ExecutionTarget | null;
  task?: string;
  updated_at: string;
}

export interface FirstWorkflowStateResponse {
  ok: true;
  state: FirstWorkflowState | null;
}

export type QualificationRisk =
  | "read_only"
  | "state_changing"
  | "consequential"
  | "irreversible";
export type QualificationExecutableRisk = "reversible" | "irreversible";
export type QualificationEffectKind = "record_written" | "field_equals";
export type QualificationCaseKind =
  | "representative"
  | "ambiguity"
  | "wrong_identity"
  | "stale_identity"
  | "weak_effect"
  | "missing_effect";
export type QualificationIdentitySourceKind =
  | "structured"
  | "identifier_region"
  | "captured_context"
  | "application"
  | "session"
  | "workflow_state";
export type QualificationIdentitySignalKey =
  | "subject_name"
  | "record_id"
  | "secondary_identifier"
  | "application"
  | "session"
  | "workflow_state";
export type QualificationIdentityEnforcement =
  | "canonical_ladder"
  | "signal_quorum";
export type QualificationIdentityMatch = "exact" | "normalized";
export type QualificationIdentityNormalizer =
  | "unicode_nfkc"
  | "casefold"
  | "collapse_whitespace"
  | "strip_punctuation";
export type QualificationTargetKind =
  | "web"
  | "windows"
  | "macos"
  | "linux"
  | "rdp"
  | "citrix";

export interface QualificationIdentity {
  applicable: boolean;
  armed?: boolean | null;
  reason?: string | null;
  phi_free: boolean;
  has_structured: boolean;
  has_identifier_crop: boolean;
}

export interface QualificationEffect {
  kind: string;
  summary: string;
  risk: QualificationExecutableRisk;
  needs_operator_confirmation: boolean;
}

export interface QualificationIdentitySource {
  kind: QualificationIdentitySourceKind;
  label: string;
  match: string;
  region?: [number, number, number, number];
}

export interface QualificationIdentitySignal {
  key: QualificationIdentitySignalKey;
  source: QualificationIdentitySourceKind;
  match: QualificationIdentityMatch;
  normalizers: QualificationIdentityNormalizer[];
  region?: [number, number, number, number] | null;
  extract_pattern?: string | null;
  expected_value?: string | null;
  params: string[];
}

export interface QualificationValueExpression {
  source: "parameter" | "literal";
  value?: string | null;
}

export interface QualificationEditableEffect {
  index: number;
  kind: QualificationEffectKind;
  match: Record<string, QualificationValueExpression | null>;
  field?: string | null;
  value?: QualificationValueExpression | null;
  expected_count: number;
  idempotency_key?: QualificationValueExpression | null;
  key_field: string;
  count_new_only: boolean;
  risk: QualificationExecutableRisk;
  needs_operator_confirmation: boolean;
  verification_tier?: number | null;
  effect_contract_hash: string;
}

export interface QualificationActionControls {
  step_id: string;
  /** Role and accessible name the recorder saved for the clicked control. */
  target?: { role?: string | null; name?: string | null } | null;
  execution_paths: ("gui" | "api")[];
  classification?: {
    step_id: string;
    classification: QualificationRisk | "unknown";
    explanation: string;
    operator_confirmed: boolean;
  } | null;
  identity: {
    can_arm: boolean;
    armed: boolean;
    sources: QualificationIdentitySource[];
    policy?: {
      step_id: string;
      enforcement: QualificationIdentityEnforcement;
      signals: QualificationIdentitySignal[];
      quorum: number;
    } | null;
  };
  effects: QualificationEditableEffect[];
}

export interface QualificationParameter {
  name: string;
  type: string;
  secret: boolean;
  required: boolean;
  example: string | null;
  choices: string[];
}

export interface QualificationNode {
  id: string;
  index: number;
  kind: NodeKind;
  title: string;
  action?: string | null;
  resolution?: {
    top_rung?: string | null;
    rungs: {
      name: string;
      label: string;
      present: boolean;
      detail: string;
    }[];
  } | null;
  risk?: QualificationExecutableRisk | null;
  identity?: QualificationIdentity | null;
  effects: QualificationEffect[];
  postconditions: string[];
  halts: string[];
  badges: string[];
}

export interface QualificationBusinessDecisionOption {
  id: string;
  label: string;
  value: string;
  target: string;
  required_evidence: string[];
}

export interface QualificationBusinessDecisionContract {
  schema_version: "openadapt.business-decision/v1";
  question: string;
  authorized_roles: string[];
  output_param: string;
  options: QualificationBusinessDecisionOption[];
  evidence_requirements: { id: string; label: string }[];
  expires_after_s: number;
  revalidation: {
    kind: "text_present" | "anchor_resolves";
    text: string | null;
    state_id: string | null;
  } | null;
  editable: boolean;
}

export interface QualificationBusinessDecisionState {
  id: string;
  kind: string;
  title: string;
  has_revalidation_anchor: boolean;
  can_insert_before: boolean;
  decision: QualificationBusinessDecisionContract | null;
}

export interface QualificationBusinessDecisionControls {
  available: boolean;
  required_flow_capability: "qualification.set_business_decision";
  graphs: {
    id: string;
    label: string;
    entry: string;
    states: QualificationBusinessDecisionState[];
  }[];
}

/**
 * Local-only qualification evidence for an institutional-judgment case.
 *
 * A reference never contains a screenshot, a record value, or free text. The
 * Desktop and Flow resolve it inside the customer boundary.
 */
export interface LocalEvidenceRefV1 {
  relative_path: string;
  sha256: string;
  kind: "frame" | "recording" | "report" | "document" | "system_read";
}

export type JudgmentFactTypeV1 =
  | "boolean"
  | "integer"
  | "number"
  | "string"
  | "enum";

export interface JudgmentFactFieldV1 {
  type: JudgmentFactTypeV1;
  allowed_values?: string[];
}

export interface JudgmentFactSchemaV1 {
  schema_version: "openadapt.judgment-fact-schema/v1";
  fields: Record<string, JudgmentFactFieldV1>;
}

export interface JudgmentFactSchemaBindingV1 {
  graph_id: string;
  state_id: string;
  fact_schema: JudgmentFactSchemaV1;
}

export interface JudgmentCaseProvenanceV1 {
  source: string;
  source_ref_sha256: string;
  reviewer_role: string;
  reviewer_principal_ref_sha256: string;
}

export interface JudgmentDecisionBindingV1 {
  graph_id: string;
  state_id: string;
  workflow_contract_sha256: string;
  decision_contract_sha256: string;
}

export type JudgmentDispositionV1 =
  | "automatic_rule"
  | "human_node"
  | "more_evidence_required";

/** The exact local qualification payload owned and validated by Flow. */
export interface JudgmentCaseV1 {
  id: string;
  decision: JudgmentDecisionBindingV1;
  fact_schema_sha256: string;
  facts: Record<string, boolean | number | string>;
  local_evidence: LocalEvidenceRefV1[];
  review_note_ref?: LocalEvidenceRefV1 | null;
  provenance: JudgmentCaseProvenanceV1;
  disposition: JudgmentDispositionV1;
  reviewed_rule_id?: string | null;
  option_id?: string | null;
  contrast_case_ids: string[];
}

/**
 * Flow supplies this local read model. It is intentionally not a portable
 * decision-task type and it cannot authorize a runtime answer.
 */
export interface JudgmentCaseCaptureContextV1 {
  decision: JudgmentDecisionBindingV1;
  fact_schema: JudgmentFactSchemaV1;
  fact_schema_sha256: string;
  options: { id: string; label: string }[];
  authorized_roles: string[];
  cases: JudgmentCaseV1[];
}

export interface JudgmentCaseQualificationReportV1 {
  schema_version: "openadapt.judgment-case-report/v1";
  workflow_contract_sha256: string;
  passed: boolean;
  case_count: number;
  automatic_case_count: number;
  retained_human_authority_count: number;
  findings: { code: string; case_id?: string | null; message: string }[];
}

export interface QualificationJudgmentCaseControls {
  available: boolean;
  required_flow_capability: "qualification.set_judgment_cases";
  contexts: JudgmentCaseCaptureContextV1[];
  report: JudgmentCaseQualificationReportV1 | null;
}

export interface QualificationViolation {
  rule: string;
  step_id?: string | null;
  reason: string;
}

export interface QualificationFinding {
  severity: "info" | "warn" | "error";
  code: string;
  step_id?: string | null;
  message: string;
}

export interface QualificationProject {
  ok: true;
  workflow_id: string;
  policy: string;
  qualification_schema: "openadapt.qualification-project/v1";
  migration_required: boolean;
  draft_environment?: boolean;
  project: {
    schema_version: "openadapt.qualification-project/v1";
    project_id: string;
    revision: number;
    environment: {
      target_kind: QualificationTargetKind;
      application: string;
      application_version: string;
      environment_digest: string;
      runtime_version: string;
      required_capabilities: string[];
    };
    minimum_effect_tier: number;
    cases: {
      id: string;
      kind: string;
      description: string;
      input_ref?: string | null;
      expected_outcome: string;
      required: boolean;
      action_targets?: { step_id: string; actuation_path: "gui" | "api" }[];
      fault_target?: { step_id: string; actuation_path: "gui" | "api" } | null;
      results: {
        project_revision: number;
        runner_capabilities: string[];
        status: "passed" | "failed" | "blocked";
        observed_outcome: string;
        evidence: {
          kind: string;
          sha256: string;
          relative_path: string;
        }[];
      }[];
    }[];
    last_certification?: {
      passed: boolean;
      project_revision: number;
      report_sha256: string;
      certified_at: string;
    } | null;
  } | null;
  capability_coverage: {
    required: string[];
    observed: string[];
    missing: string[];
    satisfied: boolean;
    cases: {
      case_id: string;
      has_current_receipt: boolean;
      has_current_result: boolean;
      status: "passed" | "failed" | "blocked" | null;
      observed: string[];
      missing: string[];
      runtime_version: string | null;
      target_kind: QualificationTargetKind | null;
    }[];
  };
  report: {
    schema_version: "openadapt.qualification-report/v1";
    passed: boolean;
    action_count: number;
    state_changing_action_count: number;
    consequential_action_count: number;
    identity_covered_action_count: number;
    effect_required_action_count: number;
    effect_covered_action_count: number;
    minimum_effect_tier?: number | null;
    case_count: number;
    passed_case_count: number;
    refusals: {
      code: string;
      path: string;
      message: string;
      step_id?: string | null;
      case_id?: string | null;
      details: Record<string, string | number | boolean>;
    }[];
  };
  certification_current: boolean;
  /** Flow's program-graph spec (`build_program_graph(...).model_dump()`). */
  graph: {
    spec_version?: number;
    bundle: {
      name: string;
      schema_version: number;
      action_count: number;
      irreversible_count: number;
      identity_armed_count: number;
      identity_unarmed_count: number;
      effect_count: number;
      encrypted: boolean;
      provenance: {
        content_digest?: string | null;
      };
    };
    nodes: QualificationNode[];
    edges: { source: string; target: string; kind: EdgeKind; label: string }[];
    /** The compiled named sections (the bundle's sections.json), when Flow has them. */
    sections?: ProgramGraphSection[];
  };
  lint: {
    findings: QualificationFinding[];
    consequential_steps: number;
    effect_covered_consequential_steps: number;
  };
  certification: {
    policy_name: string;
    workflow_name: string;
    passed: boolean;
    n_steps: number;
    violations: QualificationViolation[];
  };
  provenance: {
    policy_name?: string | null;
    certified: boolean;
    certification_status?: string | null;
    certified_at?: string | null;
  };
  controls: {
    parameters: QualificationParameter[];
    actions: Record<string, QualificationActionControls>;
    business_decisions: QualificationBusinessDecisionControls;
    judgment_cases: QualificationJudgmentCaseControls;
  };
}

export interface QualificationRefusal {
  ok: false;
  workflow_id: string;
  error: string;
}

/** One named section of the compiled program (Flow's GraphSection). */
export interface ProgramGraphSection {
  id: string;
  title: string;
  subtitle: string;
  kind: "fields" | "save" | "steps";
  title_source: "ui" | "narration" | "fields" | "person";
  nodes: string[];
  section: string;
  steps: string[];
  fields?: string[];
}

export type QualificationResponse =
  | QualificationProject
  | QualificationRefusal;

export interface StepFrame {
  /** Inert local data:image/* URI only; never a remote URL. */
  data_url: string;
  width?: number;
  height?: number;
  /** Optional pixel coordinate of the acted target in the frame. */
  focus?: { x: number; y: number } | null;
  captured_at?: string | null;
}

export interface RunStep {
  index: number;
  action: string;
  target: string;
  state: StepState;
  latency_ms?: number | null;
  effect?: "verified" | "not_verified" | "checking" | null;
  /** Optional local on-device screenshots retained before/after the step. */
  before_screenshot?: string | StepFrame | null;
  after_screenshot?: string | StepFrame | null;
}

export interface RunReport {
  ok: boolean;
  outcome: ExecutionOutcome;
  /** Flow's transaction outcome, forwarded only when consistent with `outcome`. */
  transaction_outcome?: string | null;
  stop_kind?: WorkItem["halt_kind"];
  /** Flow marked a step of this run as a safety halt. */
  safety_halt?: boolean;
  pre_action_refusal: false;
  error?: string;
  run_id: string;
  workflow_id: string;
  workflow_name: string;
  total_steps: number;
  steps: RunStep[];
  halt?: {
    step_index: number;
    step_intent: string;
    reason: string;
    resolver_rung?: string;
  } | null;
  metrics?: { duration_s?: number; cost_usd?: number } | null;
  outcome_details?: {
    profile: "demo" | "standard" | "regulated" | null;
    production_eligible: boolean;
    execution_completed: boolean;
    required_contracts: ExecutionContractCounts;
    passed_contracts: ExecutionContractCounts;
    evidence_classes: string[];
    model_calls: number;
    external_network_calls: "none" | "observed" | "unknown";
    compensation_actions: number;
  } | null;
  dry_run?: {
    reached_boundary: boolean;
    checks: { code: string; detail: string; passed: boolean; step_id?: string | null }[];
  };
  persistence?: {
    state: "persisted" | "degraded" | "failed";
    retryable: boolean;
    message: string;
  };
}

export interface RunPersistenceRetryResponse {
  ok: boolean;
  report?: RunReport;
  error?: string;
}

export interface ExecutionContractCounts {
  authorization: number;
  identity: number;
  postcondition: number;
  effect: number;
}

export interface ExecutionRefusal {
  ok: false;
  outcome: "refused";
  pre_action_refusal: true;
  error: string;
}

export type ExecutionResponse = RunReport | ExecutionRefusal;

export type PreciseExecutionOutcome =
  | "VERIFIED"
  | "COMPLETED_UNVERIFIED"
  | "HALTED"
  | "FAILED"
  | "ROLLED_BACK";

export type ExecutionOutcome =
  | PreciseExecutionOutcome
  | "success"
  | "halt"
  | "unknown";

export interface BrowserRuntimeStatus {
  workflow_id: string;
  state: "checking" | "installing" | "ready" | "error";
  detail: string;
}

export interface ReplayProgress {
  workflow_id: string;
  state:
    | "running"
    | "halted"
    | "done"
    | "completed_unverified"
    | "failed"
    | "rolled_back"
    | "unknown"
    | "error";
  backend: TargetBackend | "configured";
  /** Precise runtime contract outcome. Legacy state alone never proves VERIFIED. */
  outcome?: ExecutionOutcome;
  mode?: "replay" | "governed" | "managed";
  profile?: "demo" | "standard" | "regulated" | null;
  current_step?: number | null;
  total_steps?: number | null;
  duration_s?: number | null;
  evidence_classes?: string[];
  model_calls?: number | null;
  external_network_calls?: "none" | "observed" | "unknown" | null;
}

export interface SyncState {
  /** ``local``: not signed in to Cloud, so nothing is backed up there. */
  state: "synced" | "pushing" | "offline" | "paused" | "local";
  queued: number;
}

export interface NeedsAttention {
  count: number;
  open_halts: number;
  open_items?: number;
  failed_runs: number;
}

export interface PermissionStatus {
  screen_recording: boolean | null;
  accessibility: boolean | null;
  input_monitoring: boolean;
  control_permission?: {
    setup_mode: "legacy" | "app_selection" | "unknown";
    label: string;
    settings_url: string;
    instructions: string;
  };
}

export interface FfmpegRuntimeStatus {
  phase:
    | "checking"
    | "downloading"
    | "verifying"
    | "ready"
    | "error"
    | "unavailable";
  source: "managed" | "override";
  runtime_version: string;
  target: string;
  path?: string | null;
  ffprobe_path?: string | null;
  detail?: string | null;
}

export interface PresentationExportStatus {
  ready: boolean;
  reason?: string | null;
  media_sha256?: string;
  media_frame_count?: number;
}

export interface PresentationExportResult {
  ok: true;
  path: string;
  sha256: string;
  source_media_sha256: string;
  media_frame_count: number;
  raw_media_unchanged: true;
  placement_policy: "step-stable-collision-aware-bottom-corner";
}

// Hosted runner state and terminal outcomes.

export type RunnerState =
  | "disabled"
  | "stopping"
  | "offline"
  | "polling"
  | "running"
  | "paused"
  | "reauth_required"
  | "incompatible"
  | "error";

export interface RunnerRun {
  run_id: string;
  phase?: string;
  outcome?: string | null;
  reason?: string | null;
  updated_at?: string;
  workflow_id?: string | null;
}

export interface RunnerStatus {
  enabled: boolean;
  state: RunnerState;
  runner_id?: string | null;
  registered?: boolean;
  host?: string;
  last_error?: string | null;
  last_seen_at?: string | null;
  last_runs: RunnerRun[];
}

// The grounding-model config (engine runtime.grounding_model), resolved from the
// cloud effective policy. Admin-scoped Tier-3 egress capability: OFF by default,
// fail-closed. The desktop renders it READ-ONLY (the canonical write path is the
// cloud dashboard) — the raw API key is never here, only the env-var NAME.
export type GroundingProvider = "anthropic" | "openai_compatible";
export interface GroundingModelConfig {
  enabled: boolean;
  provider: GroundingProvider;
  base_url: string;
  model: string;
  api_key_env: string;
  phi_grounding_allowlist: string[];
  phi_egress_attested: boolean;
}

// A minimal view of GET /api/policy/effective (resolved by the cloud control
// plane, fetched + cached fail-closed by the engine — see openadapt_desktop/policy.py /
// docs/POLICY_SYNC.md). Only the fields the grounding-model section needs are
// typed here.
export interface EffectivePolicy {
  is_admin: boolean;
  grounding_model: GroundingModelConfig;
  resolved_at?: string;
  offline?: boolean;
  /**
   * Where the engine got it: "network", "cache", or "fail-closed-default"
   * when neither Cloud nor a saved copy answered (no organization policy).
   */
  source?: string;
}

/** A run waiting for a person to approve a save (``get_item_approval``). */
export interface ItemApprovalState {
  ok: boolean;
  running: boolean;
  waiting: boolean;
  workflow_id?: string;
  /** "practice" for Check it's practice item, "item" for Run it. */
  kind?: "practice" | "item";
  error?: string;
  request?: {
    request_id: string;
    request_sha256: string;
    step_id: string;
    step_intent: string;
    /** When the run stops waiting and stops without saving. */
    answer_by: string | null;
    /** The filled form as a data URL, or null when it can't be shown. */
    screenshot: string | null;
    /** The item's own values, as given. Local only. */
    values: { name: string; value: string }[];
  };
}

export interface ItemApprovalAnswer {
  ok: boolean;
  decision?: "approved" | "declined";
  error?: string;
  code?: string;
  /** Where the approver key is set up after this refusal. */
  setup?: "in_app" | "terminal";
}

/** This computer's approver key. Never the key itself. */
export interface ApproverKeyStatus {
  ok: boolean;
  error?: string;
  code?: string;
  /** The app can keep the key behind Touch ID (a Mac with a Secure Enclave). */
  supported?: boolean;
  /** Stored and registered: approvals from this computer can count. */
  set_up?: boolean;
  stored?: boolean;
  registered?: boolean;
  principal?: string | null;
  fingerprint?: string | null;
  /** The terminal steps, where the app can't set the key up. */
  instructions?: string;
}

/** One stop in the review queue (openadapt.desktop-stop-card/v1). */
export interface StopCard {
  schema: "openadapt.desktop-stop-card/v1";
  card_id: string;
  kind:
    | "approve_save"
    | "same_record"
    | "confirm_save"
    | "halted"
    | "resume_checkpoint"
    | "rearm_problems_only"
    | "exception";
  /** With kind "exception": the run's closed exception kind (second_factor, ...). */
  exception_kind?:
    | "second_factor"
    | "unexpected_dialog"
    | "session_expired"
    | "timeout_or_stall"
    | "possible_duplicate"
    | "ambiguous_record"
    | "cannot_complete";
  source: { type: "item" | "approval" | "switch" | "exception" | "resume"; id: string; [key: string]: unknown };
  workflow_id: string;
  task_name: string;
  label: string;
  question: string;
  summary: string;
  evidence: {
    source: { field: string; label: string; value: string }[];
    record: { field: string; value: string }[];
    differences: { field: string; label: string; source: string; record: string; same: boolean }[];
    /** Possible matches the app listed; fields say which values equal the item's. */
    candidates: {
      text: string;
      fields: { field: string; label: string; value: string; same: boolean }[];
    }[];
    reason: string;
    step: string;
    expected: string;
    observed: string;
    screenshot: { item_id: string } | { approval: string } | null;
  };
  choices: { id: string; label: string; consequence: string }[];
  expires_at: string | null;
  created_at: string | null;
  batch_key: string | null;
  status: string;
}

export interface StopCardsResponse {
  ok: boolean;
  cards: StopCard[];
  error?: string;
  approver_key?: {
    ready: boolean;
    in_app: boolean;
    touch_id: boolean;
    /** A root is pinned (else no person's answer counts). */
    pinned?: boolean;
    /** An administrator pinned it (``openadapt-desktop approver-pin``). */
    anchored?: boolean;
  };
}

export interface StopAnswer {
  ok: boolean;
  error?: string;
  code?: string;
  changed?: number;
  results?: { card_id: string; ok: boolean; error?: string | null }[];
}

/** Usage stats and the update-check switch (privacy_settings.py). */
export interface PrivacySettings {
  /** The saved answer; null until the person gives one. */
  usage_stats: "share" | "off" | null;
  /** Whether usage stats are on right now, whatever decided it. */
  usage_stats_enabled: boolean;
  /** True until the person answers, while usage stats are on by default. */
  show_usage_stats_notice: boolean;
  /** The rule Settings can't change ("mdm_policy", "env:DO_NOT_TRACK", ...), or null. */
  usage_stats_managed_by: string | null;
  usage_stats_managed_by_env: boolean;
  update_check: boolean;
  update_check_managed_by_env: boolean;
}

/** The last update check against the Desktop releases (updates.py). */
export interface UpdateStatus {
  enabled: boolean;
  managed_by_env: boolean;
  current_version: string;
  latest_version: string | null;
  available: boolean;
  url: string;
  checked_at: number | null;
}
