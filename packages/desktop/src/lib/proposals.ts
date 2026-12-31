// A run proposed by the person's agent, or loaded from a request, as the window
// holds it. The engine keeps
// the original and checks it again when the person presses Run.
import { useEffect, useState } from "react";

export interface IntentProposal {
  proposal_id: string;
  workflow_id: string;
  workflow_name: string;
  /** Every value the run would use, the fixed ones from Check it included. */
  params: Record<string, string | number>;
  authority: "read_only" | "stage_draft" | "commit_final";
  source: "voice" | "agent_request" | "work_request";
  /** What to read before this can start: suspicious lines in the request,
   *  or an address outside the workspace's domains. */
  warnings?: string[];
  /** SHA-256 of the record it is for. The record's name is never kept. */
  record_sha256?: string | null;
  created_at?: string;
  expires_at: string;
}

export const PROPOSAL_DOES: Record<IntentProposal["authority"], string> = {
  read_only: "Only reads. Saves nothing.",
  stage_draft: "Saves a draft, after you approve it.",
  commit_final: "Makes the final save, after you approve it.",
};

/** The values as the form and the engine take them. */
export function proposalValues(proposal: IntentProposal): Record<string, string> {
  return Object.fromEntries(
    Object.entries(proposal.params).map(([name, value]) => [name, String(value)]),
  );
}

/** A short code that tells proposals for different records apart. */
export function recordCode(proposal: IntentProposal): string {
  return (proposal.record_sha256 ?? "").slice(0, 8);
}

/** Milliseconds left. A time that can't be read counts as expired. */
export function msLeft(proposal: IntentProposal): number {
  const until = Date.parse(proposal.expires_at);
  return Number.isNaN(until) ? 0 : until - Date.now();
}

export function timeOfDay(iso: string | undefined): string {
  const at = Date.parse(iso ?? "");
  return Number.isNaN(at)
    ? ""
    : new Date(at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

/** True from the moment the proposal expires, without waiting for an event. */
export function useExpired(proposal: IntentProposal | null): boolean {
  const [, tick] = useState(0);
  useEffect(() => {
    if (!proposal) return;
    const left = msLeft(proposal);
    if (left <= 0) return;
    const timer = setTimeout(() => tick((count) => count + 1), left + 1);
    return () => clearTimeout(timer);
  }, [proposal]);
  return proposal !== null && msLeft(proposal) <= 0;
}
