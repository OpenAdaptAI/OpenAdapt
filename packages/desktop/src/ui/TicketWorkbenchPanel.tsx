// MSP Ticket Workbench: per-client isolated KB search, cited client replies,
// internal technical notes, edit-learning memory, and zero-PHI monthly proof report.
import { useEffect, useState } from "react";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { Button, Callout, Card, CardHead, Field, Pill } from "./primitives";

interface ClientWorkspace {
  client_id: string;
  display_name: string;
  vdi_session_prefix?: string;
  kb_doc_count?: number;
  learned_rule_count?: number;
  stats?: {
    drafts_generated?: number;
    accepted_unchanged?: number;
    accepted_with_edits?: number;
    rejected?: number;
    estimated_minutes_saved?: number;
  };
}

interface Citation {
  chunk_id: string;
  source_file: string;
  heading: string;
  line_start: number;
  line_end: number;
  snippet: string;
  score: number;
}

interface DraftResult {
  ok: boolean;
  error?: string;
  draft_id?: string;
  client_id?: string;
  mode?: string;
  category?: string;
  summary?: string;
  client_reply?: string;
  internal_notes?: string;
  troubleshooting_steps?: string[];
  citations?: Citation[];
  applied_learned_rules?: string[];
  flagged_instructions?: string[];
}

interface SyntheticTicket {
  id: string;
  title: string;
  category: string;
  body: string;
}

export function TicketWorkbenchPanel() {
  const [open, setOpen] = useState(false);
  const [clients, setClients] = useState<ClientWorkspace[]>([]);
  const [clientId, setClientId] = useState("synthetic-msp-demo");
  const [syntheticTickets, setSyntheticTickets] = useState<SyntheticTicket[]>([]);
  const [ticketText, setTicketText] = useState("");
  const [draft, setDraft] = useState<DraftResult | null>(null);
  const [editedReply, setEditedReply] = useState("");
  const [learnedRule, setLearnedRule] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reportHtml, setReportHtml] = useState<string | null>(null);

  async function refreshClients() {
    const res = await engineTry<{ ok: boolean; clients: ClientWorkspace[] }>(
      CMD.LIST_MSP_CLIENTS,
      {},
      { ok: true, clients: [] },
    );
    if (res.ok && res.clients) {
      setClients(res.clients);
      if (res.clients.length && !res.clients.some((c) => c.client_id === clientId)) {
        setClientId(res.clients[0].client_id);
      }
    }
  }

  useEffect(() => {
    if (open) {
      void refreshClients();
    }
  }, [open]);

  async function loadSyntheticSandbox() {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await engineInvoke<{
        ok: boolean;
        client_id: string;
        kb_docs: string[];
        synthetic_tickets: SyntheticTicket[];
        error?: string;
      }>(CMD.SEED_SYNTHETIC_TICKET_SANDBOX, {});
      if (!res.ok) {
        setError(res.error || "Could not load synthetic sandbox.");
        return;
      }
      setClientId(res.client_id);
      setSyntheticTickets(res.synthetic_tickets || []);
      if (res.synthetic_tickets?.length) {
        setTicketText(res.synthetic_tickets[0].body);
      }
      setNotice(
        `Loaded synthetic MSP sandbox (${res.kb_docs.length} local runbooks, ${res.synthetic_tickets.length} sample tickets).`,
      );
      await refreshClients();
    } catch (err) {
      setError(`Could not load synthetic sandbox: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function analyzeAndDraft() {
    if (!ticketText.trim()) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    setReportHtml(null);
    try {
      const res = await engineInvoke<DraftResult>(CMD.DRAFT_TICKET_RESPONSE, {
        client_id: clientId,
        ticket_text: ticketText,
      });
      if (!res.ok) {
        setError(res.error || "Could not generate ticket draft.");
        return;
      }
      setDraft(res);
      setEditedReply(res.client_reply || "");
      await refreshClients();
    } catch (err) {
      setError(`Drafting failed: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function approveAndLearn(decision: "approved" | "rejected") {
    if (!draft?.draft_id) return;
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const res = await engineInvoke<{
        ok: boolean;
        edited?: boolean;
        learned_rule_saved?: string | null;
        stats?: ClientWorkspace["stats"];
        error?: string;
      }>(CMD.APPROVE_TICKET_DRAFT, {
        client_id: clientId,
        draft_id: draft.draft_id,
        decision,
        original_reply: draft.client_reply || "",
        final_reply: editedReply,
        learned_rule: learnedRule.trim() || undefined,
      });
      if (!res.ok) {
        setError(res.error || "Could not save approval.");
        return;
      }
      setLearnedRule("");
      setNotice(
        decision === "approved"
          ? res.learned_rule_saved
            ? `Approved and saved learned rule for ${clientId}: "${res.learned_rule_saved}"`
            : `Approved draft for ${clientId} (${res.edited ? "edited" : "unchanged"}).`
          : `Marked draft rejected for ${clientId}.`,
      );
      await refreshClients();
    } catch (err) {
      setError(`Could not record decision: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function exportMonthlyReport() {
    const active = clients.find((c) => c.client_id === clientId);
    const stats = active?.stats || {};
    const accepted = Number(stats.accepted_unchanged || 0);
    const edited = Number(stats.accepted_with_edits || 0);
    const total = Math.max(accepted + edited, Number(stats.drafts_generated || 0));
    const hours = Number(stats.estimated_minutes_saved || 0) / 60;
    setBusy(true);
    setError(null);
    try {
      const res = await engineInvoke<{ ok: boolean; html?: string; error?: string }>(
        CMD.EXPORT_MSP_MONTHLY_REPORT,
        {
          msp_name: active?.display_name || clientId,
          period_label: new Date().toISOString().slice(0, 7),
          runs_total: total,
          verified_runs: accepted + edited,
          approval_stops: accepted + edited,
          call_pauses: 0,
          drafts_accepted: accepted,
          drafts_edited: edited,
          hours_saved: Number(hours.toFixed(1)),
          show_openadapt_badge: true,
        },
      );
      if (!res.ok || !res.html) {
        setError(res.error || "Could not export monthly report.");
        return;
      }
      setReportHtml(res.html);
      setNotice("Generated zero-PHI monthly proof report (aggregate counters only).");
    } catch (err) {
      setError(`Report export failed: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  const activeClient = clients.find((c) => c.client_id === clientId);

  return (
    <Card>
      <CardHead
        title="Ticket workbench (local KB + cited drafts)"
        sub="Search a client's isolated local runbooks, draft client replies and internal notes, and save your edits so future drafts improve. Nothing is sent without your approval."
      />
      <div className="row" style={{ marginBottom: open ? 12 : 0 }}>
        <Button size="sm" variant="ghost" onClick={() => setOpen((v) => !v)}>
          {open ? "Hide workbench" : "Open workbench"}
        </Button>
      </div>

      {open && (
        <div className="field">
          <div className="row" style={{ gap: 8, flexWrap: "wrap", alignItems: "flex-end" }}>
            <Field label="Client workspace (isolated)" htmlFor="tw-client">
              <select
                id="tw-client"
                className="input"
                value={clientId}
                onChange={(e) => setClientId(e.target.value)}
              >
                {clients.length === 0 && (
                  <option value="synthetic-msp-demo">synthetic-msp-demo</option>
                )}
                {clients.map((c) => (
                  <option key={c.client_id} value={c.client_id}>
                    {c.display_name} ({c.kb_doc_count ?? 0} KB docs, {c.learned_rule_count ?? 0} rules)
                  </option>
                ))}
              </select>
            </Field>
            <Button size="sm" variant="ghost" disabled={busy} onClick={loadSyntheticSandbox}>
              Load synthetic MSP sandbox
            </Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={exportMonthlyReport}>
              Export monthly proof report (zero-PHI)
            </Button>
          </div>

          {activeClient?.stats && (
            <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
              <Pill tone="neutral">
                Drafts: {activeClient.stats.drafts_generated ?? 0}
              </Pill>
              <Pill tone="ok">
                Accepted unchanged: {activeClient.stats.accepted_unchanged ?? 0}
              </Pill>
              <Pill tone="neutral">
                Edited: {activeClient.stats.accepted_with_edits ?? 0}
              </Pill>
              <Pill tone="ok">
                Est. saved: {Number(activeClient.stats.estimated_minutes_saved ?? 0).toFixed(1)} min
              </Pill>
            </div>
          )}

          {syntheticTickets.length > 0 && (
            <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
              {syntheticTickets.map((t) => (
                <Button
                  key={t.id}
                  size="sm"
                  variant="ghost"
                  onClick={() => setTicketText(t.body)}
                >
                  {t.id}: {t.category}
                </Button>
              ))}
            </div>
          )}

          <Field label="Support ticket text" htmlFor="tw-ticket">
            <textarea
              id="tw-ticket"
              className="input"
              rows={4}
              value={ticketText}
              onChange={(e) => setTicketText(e.target.value)}
              placeholder="Paste a support ticket or click 'Load synthetic MSP sandbox' above..."
            />
          </Field>

          <div className="row" style={{ gap: 8 }}>
            <Button
              size="sm"
              disabled={busy || !ticketText.trim()}
              onClick={analyzeAndDraft}
            >
              {busy ? "Analyzing..." : "Analyze and draft"}
            </Button>
          </div>

          {draft && (
            <div className="field" style={{ marginTop: 12 }}>
              <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                <Pill tone="neutral">Category: {draft.category}</Pill>
                <Pill tone="ok">
                  Citations: {draft.citations?.length ?? 0}
                </Pill>
                <Pill tone="warn">Requires approval before sending</Pill>
              </div>

              {draft.flagged_instructions && draft.flagged_instructions.length > 0 && (
                <Callout tone="warn" title="Suspicious instructions flagged in ticket text">
                  {draft.flagged_instructions.join(" | ")}
                </Callout>
              )}

              <Field label="Drafted client reply (editable)" htmlFor="tw-reply">
                <textarea
                  id="tw-reply"
                  className="input"
                  rows={5}
                  value={editedReply}
                  onChange={(e) => setEditedReply(e.target.value)}
                />
              </Field>

              <Field label="Internal technical notes" htmlFor="tw-notes">
                <textarea
                  id="tw-notes"
                  className="input"
                  rows={4}
                  readOnly
                  value={draft.internal_notes || ""}
                />
              </Field>

              {draft.citations && draft.citations.length > 0 && (
                <div>
                  <div className="muted" style={{ fontSize: 12, marginBottom: 4 }}>
                    Local KB citations ({clientId}):
                  </div>
                  <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12 }}>
                    {draft.citations.map((c) => (
                      <li key={c.chunk_id}>
                        <code>
                          {c.source_file} L{c.line_start}-{c.line_end}
                        </code>{" "}
                        ({c.heading})
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              <Field
                label="Optional rule to remember for this client"
                htmlFor="tw-rule"
                hint="Example: Always include expected follow-up window in client replies."
              >
                <input
                  id="tw-rule"
                  className="input"
                  value={learnedRule}
                  onChange={(e) => setLearnedRule(e.target.value)}
                  placeholder="Optional preference for future drafts..."
                />
              </Field>

              <div className="row" style={{ gap: 8 }}>
                <Button size="sm" disabled={busy} onClick={() => approveAndLearn("approved")}>
                  Approve and learn
                </Button>
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={busy}
                  onClick={() => approveAndLearn("rejected")}
                >
                  Reject draft
                </Button>
              </div>
            </div>
          )}

          {reportHtml && (
            <Callout tone="info" title="Zero-PHI Monthly Proof Report ready">
              HTML report generated ({reportHtml.length} bytes, aggregate counters only — zero
              ticket text or screenshots).
            </Callout>
          )}

          {error && <Callout tone="crit">{error}</Callout>}
          {notice && <Callout tone="info">{notice}</Callout>}
        </div>
      )}
    </Card>
  );
}
