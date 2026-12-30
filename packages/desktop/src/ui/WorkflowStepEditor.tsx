// The step editor inside Check it: drop the wrong turns from a recording.
//
// The engine lists the steps and Flow decides what may change. A check, a save
// and an approval are protected and can't be removed. Saving never touches the
// recording or this version: it makes a new candidate, which goes through
// Check it from the start before it can run.
import { useId, useState } from "react";
import { CMD, engineInvoke } from "../lib/engine";
import { Button, Callout, Pill } from "./primitives";

type PatchOp =
  | { op: "prune_step"; step_id: string }
  | { op: "collapse_backtrack"; step_ids: string[] };

export interface EditorStep {
  id: string;
  index: number;
  text: string;
  protected: boolean;
  badge: "check" | "record_check" | "save" | "approval" | "unreviewed" | null;
  /** Flow's reason this step can't be removed on its own, or "". */
  refusal: string;
}

export interface CleanupSuggestion {
  id: string;
  kind: string;
  why: string;
  step_ids: string[];
  /** Worth a look, but never offered as a ready edit. */
  advisory: boolean;
  op: PatchOp | null;
  refusal: string;
}

export interface CleanupProposal {
  ok: boolean;
  workflow_id: string;
  error?: string;
  editable: boolean;
  reason: string;
  steps: EditorStep[];
  suggestions: CleanupSuggestion[];
  base: Record<string, unknown> | null;
  has_recording: boolean;
}

interface PatchResult {
  ok: boolean;
  error?: string;
  candidate_id?: string;
}

const BADGES: Record<NonNullable<EditorStep["badge"]>, string> = {
  check: "Check",
  record_check: "Record check",
  save: "Save",
  approval: "Needs approval",
  unreviewed: "Not reviewed",
};

const PROTECTED_WHY: Record<NonNullable<EditorStep["badge"]>, string> = {
  check: "This step checks something, so it can't be removed.",
  record_check: "This step makes sure it's the right record, so it can't be removed.",
  save: "This step saves, so it can't be removed.",
  approval: "This save waits for a person's approval, so it can't be removed.",
  unreviewed: "Nobody has said yet what this step does, so it can't be removed.",
};

/** The steps an edit removes. */
function removedBy(op: PatchOp): string[] {
  return op.op === "prune_step" ? [op.step_id] : op.step_ids;
}

export function WorkflowStepEditor({
  workflowId,
  disabled = false,
  onReview,
  onCandidate,
}: {
  workflowId: string;
  disabled?: boolean;
  /** Open the screen where a person says what each step does. */
  onReview?: () => void;
  onCandidate: (candidateId: string) => void;
}) {
  const titleId = useId();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState<"loading" | "saving" | null>(null);
  const [proposal, setProposal] = useState<CleanupProposal | null>(null);
  const [error, setError] = useState("");
  // Steps the person chose to remove one at a time.
  const [pruned, setPruned] = useState<Set<string>>(new Set());
  // Suggested detours the person chose to collapse as a whole.
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());

  async function load() {
    setBusy("loading");
    setError("");
    setPruned(new Set());
    setCollapsed(new Set());
    try {
      const response = await engineInvoke<CleanupProposal>(CMD.PROPOSE_WORKFLOW_CLEANUP, {
        workflow_id: workflowId,
      });
      if (response.ok) setProposal(response);
      else {
        setProposal(null);
        setError(response.error || "OpenAdapt couldn't read these steps.");
      }
    } catch (reason) {
      setProposal(null);
      setError(`OpenAdapt couldn't read these steps: ${String(reason)}`);
    } finally {
      setBusy(null);
    }
  }

  const steps = proposal?.steps ?? [];
  const suggestions = proposal?.suggestions ?? [];
  const inDetour = new Set(
    suggestions
      .filter((item) => item.op?.op === "collapse_backtrack" && collapsed.has(item.id))
      .flatMap((item) => removedBy(item.op as PatchOp)),
  );
  const removed = new Set([...pruned, ...inDetour]);
  const ops: PatchOp[] = [
    ...suggestions
      .filter((item) => item.op?.op === "collapse_backtrack" && collapsed.has(item.id))
      .map((item) => item.op as PatchOp),
    ...steps
      .filter((step) => pruned.has(step.id) && !inDetour.has(step.id))
      .map((step): PatchOp => ({ op: "prune_step", step_id: step.id })),
  ];

  function setRemoved(stepId: string, remove: boolean) {
    setError("");
    setPruned((current) => {
      const next = new Set(current);
      if (remove) next.add(stepId);
      else next.delete(stepId);
      return next;
    });
    // Keeping one step of a detour keeps the rest as separate choices.
    if (!remove && inDetour.has(stepId)) {
      const detours = suggestions.filter(
        (item) => collapsed.has(item.id) && item.op && removedBy(item.op).includes(stepId),
      );
      setCollapsed((current) => {
        const next = new Set(current);
        detours.forEach((item) => next.delete(item.id));
        return next;
      });
    }
  }

  function toggleDetour(id: string, on: boolean) {
    setError("");
    setCollapsed((current) => {
      const next = new Set(current);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  async function save() {
    if (!proposal?.base || ops.length === 0) return;
    setBusy("saving");
    setError("");
    try {
      const result = await engineInvoke<PatchResult>(CMD.APPLY_WORKFLOW_PATCH, {
        workflow_id: workflowId,
        patch: { ...proposal.base, ops },
      });
      if (!result.ok || !result.candidate_id) {
        setError(result.error || "OpenAdapt didn't save the candidate.");
        return;
      }
      onCandidate(result.candidate_id);
    } catch (reason) {
      setError(String(reason));
    } finally {
      setBusy(null);
    }
  }

  const unreviewed = steps.filter((step) => step.badge === "unreviewed").length;
  const locked = disabled || busy !== null;
  const textOf = (id: string) => steps.find((step) => step.id === id)?.text ?? id;
  // Flow names a step by its id. Show which row that is.
  const named = steps.find((step) => error.endsWith(` ${step.id}`));

  if (!open) {
    return (
      <div className="step-editor-closed">
        <Button
          size="sm"
          disabled={disabled}
          onClick={() => {
            setOpen(true);
            void load();
          }}
        >
          Edit recorded steps
        </Button>
        <span className="simple-sub">Remove wrong turns you made while recording.</span>
      </div>
    );
  }

  return (
    <section className="step-editor" aria-labelledby={titleId}>
      <div className="check-step-head">
        <h2 id={titleId}>Edit recorded steps</h2>
        <Button size="sm" disabled={busy === "saving"} onClick={() => setOpen(false)}>
          Close editor
        </Button>
      </div>
      <p className="simple-sub">
        Your recording and this version stay as they are. Your edits make a new
        candidate that you check again before it runs. Tasks then shows the
        candidate. The version you have now stays in All workflow versions.
      </p>

      {busy === "loading" && <p className="simple-sub">Reading the steps…</p>}
      {error && (
        <div role="alert">
          <Callout tone="warn" title={proposal ? "That edit was refused" : "No steps to show"}>
            <p>{error}</p>
            {named && (
              <p>
                That&rsquo;s step {named.index + 1}: {named.text}. Nothing was saved.
              </p>
            )}
            <div className="callout-actions">
              <Button size="sm" disabled={locked} onClick={() => void load()}>
                Read the steps again
              </Button>
            </div>
          </Callout>
        </div>
      )}
      {proposal && !proposal.editable && (
        <Callout tone="info" title="These steps can't be edited here">
          {proposal.reason}
        </Callout>
      )}

      {proposal?.editable && (
        <>
          {!proposal.has_recording && (
            <p className="simple-sub">
              The recording isn&rsquo;t on this computer, so there are no suggestions.
            </p>
          )}
          {unreviewed > 0 && (
            <Callout tone="info" title={`${unreviewed} of ${steps.length} steps aren't reviewed yet`}>
              <p>
                Say what each one does in Advanced: exact checks. You can remove the
                ones you mark as read-only.
              </p>
              {onReview && (
                <div className="callout-actions">
                  <Button size="sm" disabled={locked} onClick={onReview}>
                    Review these steps
                  </Button>
                </div>
              )}
            </Callout>
          )}
          {suggestions.length > 0 && (
            <div className="step-suggestions">
              <h3>Suggested cleanup</h3>
              <ul className="write-list">
                {suggestions.map((item) => {
                  const first = item.op ? removedBy(item.op) : item.step_ids;
                  const single = item.op?.op === "prune_step" ? item.op.step_id : null;
                  const on = single ? pruned.has(single) : collapsed.has(item.id);
                  const label = single ? "Prune" : "Collapse detour";
                  return (
                    <li key={item.id}>
                      <strong>{first.map(textOf).join(", then ")}</strong>
                      <span>{item.why}</span>
                      {item.op ? (
                        <label className="check">
                          <input
                            type="checkbox"
                            checked={on}
                            disabled={locked}
                            onChange={(event) =>
                              single
                                ? setRemoved(single, event.target.checked)
                                : toggleDetour(item.id, event.target.checked)
                            }
                          />
                          <span>
                            {label}: remove {first.length === 1 ? "this step" : `these ${first.length} steps`}
                          </span>
                        </label>
                      ) : (
                        <span>
                          {item.refusal
                            ? `Can't be removed: ${item.refusal}`
                            : "Look at it before you decide. OpenAdapt won't suggest removing it."}
                        </span>
                      )}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}

          <h3>All steps</h3>
          <ol className="step-edit-list">
            {steps.map((step) => {
              const gone = removed.has(step.id);
              const why = step.protected
                ? PROTECTED_WHY[step.badge ?? "check"]
                : step.refusal
                  ? `Can't be removed: ${step.refusal}`
                  : "";
              return (
                <li key={step.id} className={gone ? "removed" : undefined}>
                  <span className="tnum step-number">{step.index + 1}</span>
                  <div>
                    <span className="step-text">{step.text}</span>
                    {step.protected && <Pill tone="warn">{BADGES[step.badge ?? "check"]}</Pill>}
                    {gone && <Pill>Removed</Pill>}
                    {why && (
                      <span className="simple-sub" id={`${titleId}-${step.id}`}>
                        {why}
                      </span>
                    )}
                  </div>
                  <Button
                    size="sm"
                    aria-label={`${gone ? "Keep" : "Prune"} step ${step.index + 1}: ${step.text}`}
                    aria-describedby={why ? `${titleId}-${step.id}` : undefined}
                    disabled={locked || (Boolean(why) && !gone)}
                    onClick={() => setRemoved(step.id, !gone)}
                  >
                    {gone ? "Keep" : "Prune"}
                  </Button>
                </li>
              );
            })}
          </ol>
          <div className="check-actions">
            <Button
              variant="primary"
              disabled={locked || ops.length === 0}
              onClick={() => void save()}
            >
              {busy === "saving" ? "Saving…" : "Save candidate & re-check"}
            </Button>
            <span className="simple-sub">
              {removed.size === 0
                ? "Pick at least one step to remove."
                : `Removes ${removed.size} of ${steps.length} steps.`}
            </span>
          </div>
        </>
      )}
    </section>
  );
}
