// Types for request work (vertical packs, drafts, proof reports) and for what a
// run on this computer can do. Import them from ./types, which re-exports them.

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
