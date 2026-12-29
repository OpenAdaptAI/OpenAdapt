// Runs the person's agent proposed, from a spoken command or a direct request.
//
// Nothing here starts a run. "Open" goes to Run it with the values filled in;
// the person checks them and starts it there, and each save still waits for
// their click.
import { useEffect, useState } from "react";
import { CMD, EVT, engineInvoke, engineTry, onEngineEvent } from "../lib/engine";
import { humanizeInput, sentenceCase } from "../lib/outcomes";
import { Button } from "./primitives";

export interface IntentProposal {
  proposal_id: string;
  workflow_id: string;
  workflow_name: string;
  params: Record<string, string | number>;
  authority: "read_only" | "stage_draft" | "commit_final";
  source: "voice" | "agent_request";
}

interface ProposalList {
  ok: boolean;
  proposals?: IntentProposal[];
  error?: string;
}

const DOES: Record<IntentProposal["authority"], string> = {
  read_only: "Only reads. Saves nothing.",
  stage_draft: "Saves a draft, after you approve it.",
  commit_final: "Makes the final save, after you approve it.",
};

export function IntentProposals({
  onOpen,
}: {
  onOpen: (workflowId: string, values: Record<string, string>) => void;
}) {
  const [items, setItems] = useState<IntentProposal[]>([]);
  const [error, setError] = useState("");

  async function load() {
    const list = await engineTry<ProposalList | null>(CMD.LIST_INTENT_PROPOSALS, {}, null);
    setItems(Array.isArray(list?.proposals) ? list.proposals : []);
  }

  useEffect(() => {
    void load();
    const unlisten = onEngineEvent(EVT.INTENT_PROPOSALS_CHANGED, () => void load()).catch(
      () => null,
    );
    return () => {
      void unlisten.then((stop) => stop?.());
    };
  }, []);

  async function dismiss(proposalId: string) {
    setError("");
    try {
      const response = await engineInvoke<ProposalList>(CMD.DISMISS_INTENT_PROPOSAL, {
        proposal_id: proposalId,
      });
      setItems(response.proposals ?? []);
    } catch (reason) {
      setError(`OpenAdapt couldn't dismiss that: ${String(reason)}`);
    }
  }

  if (items.length === 0) return null;
  return (
    <section className="proposals" aria-labelledby="proposals-title">
      <h2 id="proposals-title">Waiting for you to start</h2>
      <p className="simple-sub">Your agent proposed these. Nothing has run.</p>
      <ul className="write-list">
        {items.map((item) => {
          const values = Object.entries(item.params);
          return (
            <li key={item.proposal_id}>
              <strong>{item.workflow_name}</strong>
              {values.map(([name, value]) => (
                <span key={name}>
                  {sentenceCase(humanizeInput(name))}: {String(value)}
                </span>
              ))}
              <span>
                {item.source === "voice" ? "From a spoken command. " : ""}
                {DOES[item.authority]}
              </span>
              <div className="row">
                <Button
                  size="sm"
                  variant="primary"
                  aria-label={`Check values and run: ${item.workflow_name}`}
                  onClick={() =>
                    onOpen(
                      item.workflow_id,
                      Object.fromEntries(values.map(([name, value]) => [name, String(value)])),
                    )
                  }
                >
                  Check values and run
                </Button>
                <Button
                  size="sm"
                  aria-label={`Dismiss: ${item.workflow_name}`}
                  onClick={() => void dismiss(item.proposal_id)}
                >
                  Dismiss
                </Button>
              </div>
            </li>
          );
        })}
      </ul>
      {error && (
        <div className="notice warn" role="alert">
          <span>{error}</span>
        </div>
      )}
    </section>
  );
}
