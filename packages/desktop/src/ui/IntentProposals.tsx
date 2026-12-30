// Runs waiting for the person: proposed by their agent, from a spoken command or
// a direct request, or loaded from a request in Run it.
//
// Nothing here starts a run. "Open" goes to Run it with the proposal; the
// person checks it and starts it there, and each save still waits for their
// click.
import { useEffect, useRef, useState } from "react";
import { CMD, EVT, engineInvoke, engineTry, onEngineEvent } from "../lib/engine";
import { humanizeInput, sentenceCase } from "../lib/outcomes";
import {
  PROPOSAL_DOES,
  msLeft,
  recordCode,
  timeOfDay,
  type IntentProposal,
} from "../lib/proposals";
import { Button } from "./primitives";

interface ProposalList {
  ok: boolean;
  proposals?: IntentProposal[];
  error?: string;
}

/** Only proposals that can still start. Never keep one with no time left. */
function live(proposals: IntentProposal[] | undefined): IntentProposal[] {
  return (proposals ?? []).filter((item) => msLeft(item) > 0);
}

export function IntentProposals({ onOpen }: { onOpen: (proposal: IntentProposal) => void }) {
  const [items, setItems] = useState<IntentProposal[]>([]);
  const [error, setError] = useState("");
  // Each request gets the next number. Only the newest answer is shown, so a
  // slow older one can't replace what a later event brought.
  const latest = useRef(0);

  async function load() {
    const request = ++latest.current;
    const list = await engineTry<ProposalList | null>(CMD.LIST_INTENT_PROPOSALS, {}, null);
    if (request !== latest.current) return;
    // No answer is not an empty list. Expired cards still go away below.
    if (Array.isArray(list?.proposals)) setItems(live(list.proposals));
  }

  useEffect(() => {
    void load();
    const unlisten = onEngineEvent(EVT.INTENT_PROPOSALS_CHANGED, () => void load()).catch(
      () => null,
    );
    return () => {
      latest.current += 1;
      void unlisten.then((stop) => stop?.());
    };
  }, []);

  // Remove a card the moment it expires; the engine sends no event for that.
  useEffect(() => {
    if (items.length === 0) return;
    const next = Math.min(...items.map(msLeft));
    const timer = setTimeout(
      () => {
        setItems(live);
        void load();
      },
      Math.max(0, next) + 1,
    );
    return () => clearTimeout(timer);
  }, [items]);

  function open(item: IntentProposal) {
    // The clock can pass the time while this computer sleeps.
    if (msLeft(item) > 0) {
      onOpen(item);
      return;
    }
    setItems((current) => current.filter((other) => other.proposal_id !== item.proposal_id));
    setError(
      item.source === "work_request"
        ? "That proposal expired. Load it from the request again."
        : "That proposal expired. Ask your agent for it again.",
    );
  }

  async function dismiss(proposalId: string) {
    setError("");
    const request = ++latest.current;
    try {
      const response = await engineInvoke<ProposalList>(CMD.DISMISS_INTENT_PROPOSAL, {
        proposal_id: proposalId,
      });
      if (request === latest.current) setItems(live(response.proposals));
    } catch (reason) {
      setError(`OpenAdapt couldn't dismiss that: ${String(reason)}`);
      void load();
    }
  }

  const waiting = live(items);
  if (waiting.length === 0 && !error) return null;
  return (
    <section className="proposals" aria-labelledby="proposals-title">
      <h2 id="proposals-title">Waiting for you to start</h2>
      {waiting.length > 0 && (
        <p className="simple-sub">
          {waiting.some((item) => item.source === "work_request")
            ? "Your agent proposed these, or you loaded them from a request. Nothing has run."
            : "Your agent proposed these. Nothing has run."}
        </p>
      )}
      <ul className="write-list">
        {waiting.map((item) => {
          const code = recordCode(item);
          const label = code ? `${item.workflow_name}, record ${code}` : item.workflow_name;
          return (
            <li key={item.proposal_id}>
              <strong>{item.workflow_name}</strong>
              {code && (
                <span>
                  For one record, code <span className="mono">{code}</span>. You confirm which
                  record is open before it runs.
                </span>
              )}
              {Object.entries(item.params).map(([name, value]) => (
                <span key={name}>
                  {sentenceCase(humanizeInput(name))}: {String(value)}
                </span>
              ))}
              <span>
                {item.source === "voice" ? "From a spoken command. " : ""}
                {item.source === "work_request" ? "From a request you analyzed. " : ""}
                {PROPOSAL_DOES[item.authority]}
              </span>
              <span>
                {timeOfDay(item.created_at) && `Proposed at ${timeOfDay(item.created_at)}. `}
                Expires at {timeOfDay(item.expires_at)}.
              </span>
              {(item.warnings ?? []).map((warning) => (
                <span key={warning}>Check this: {warning}</span>
              ))}
              <div className="row">
                <Button
                  size="sm"
                  variant="primary"
                  aria-label={`Check values and run: ${label}`}
                  onClick={() => open(item)}
                >
                  Check values and run
                </Button>
                <Button
                  size="sm"
                  aria-label={`Dismiss: ${label}`}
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
