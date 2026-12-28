// Paste an incoming ticket, email, or request and let OpenAdapt auto-select
// the matching compiled workflow, extract fields, and flag any prompt-injection text.
import { useState } from "react";
import { CMD, engineInvoke } from "../lib/engine";
import type { AutoSelectWorkflowResult, Workflow } from "../lib/types";
import { Button, Callout, Card, CardHead, Field, Pill } from "./primitives";

export function AutoSelectWorkflowPanel({
  workflows,
  onSelect,
  currentWorkflowId,
  title = "Auto-select workflow from a ticket or request",
}: {
  workflows: Workflow[];
  onSelect: (
    workflowId: string,
    extractedParams: Record<string, string>,
    flaggedInstructions: string[],
  ) => void;
  currentWorkflowId?: string;
  title?: string;
}) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<AutoSelectWorkflowResult | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function analyze() {
    if (!text.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const res = await engineInvoke<AutoSelectWorkflowResult>(
        CMD.AUTO_SELECT_WORKFLOW,
        {
          text,
          workflow_ids: workflows.map((w) => w.id),
        },
      );
      setResult(res);
      if (!res.ok && res.error) {
        setError(res.error);
      }
    } catch (err) {
      setError(`Could not analyze request: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  const matchedId = result?.matched_workflow_id ?? null;
  const extractedEntries = Object.entries(result?.extracted_params ?? {});

  return (
    <Card>
      <CardHead
        title={title}
        sub="Paste incoming ticket text to pick a matching workflow and pre-fill its inputs. Nothing runs until you confirm."
      />
      <Field
        label="Incoming ticket or request"
        htmlFor="auto-select-input"
      >
        <textarea
          id="auto-select-input"
          className="input"
          rows={4}
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder="Paste a support ticket, email, or intake note..."
        />
      </Field>
      <div className="row">
        <Button
          size="sm"
          variant="primary"
          type="button"
          disabled={busy || !text.trim()}
          onClick={() => void analyze()}
        >
          {busy ? "Analyzing..." : "Auto-select workflow"}
        </Button>
      </div>

      {error && (
        <Callout tone="warn" title="Could not match a workflow">
          {error}
        </Callout>
      )}

      {result && result.flagged_instructions.length > 0 && (
        <Callout
          tone="warn"
          title="Suspicious instruction text detected in ticket"
        >
          <p>
            Review these lines carefully before running any workflow. OpenAdapt
            treats pasted text as untrusted data, never as commands:
          </p>
          <ul>
            {result.flagged_instructions.map((line) => (
              <li key={line}>{line}</li>
            ))}
          </ul>
        </Callout>
      )}

      {result && matchedId && (
        <Callout
          tone="info"
          title={`Recommended workflow: ${result.matched_workflow_name ?? matchedId}`}
        >
          <div className="row">
            <Pill tone="ok">
              {Math.round(result.confidence * 100)}% match
            </Pill>
            <Pill tone="neutral">
              {result.mode === "llm" ? "Local/BYO model" : "Keyword match"}
            </Pill>
            {currentWorkflowId === matchedId && (
              <Pill tone="neutral">Current workflow</Pill>
            )}
          </div>
          <p>{result.reason}</p>
          {extractedEntries.length > 0 && (
            <ul>
              {extractedEntries.map(([k, v]) => (
                <li key={k}>
                  <strong>{k}:</strong> {v}
                </li>
              ))}
            </ul>
          )}
          <div className="row">
            <Button
              size="sm"
              variant="primary"
              type="button"
              onClick={() =>
                onSelect(
                  matchedId,
                  result.extracted_params,
                  result.flagged_instructions,
                )
              }
            >
              Use this workflow and fill fields
            </Button>
          </div>
        </Callout>
      )}

      {result && !matchedId && (
        <p className="page-sub">
          {result.reason || "No saved workflow matched this text."}
        </p>
      )}
    </Card>
  );
}
