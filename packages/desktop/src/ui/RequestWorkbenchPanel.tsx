// Start from a request: paste it or attach its file, get a cited draft and a
// matched workflow, and load that workflow into Run it as a proposal.
//
// The vertical pack supplies every label and field. Nothing here names a pack.
// Approving a draft saves text. It sends nothing and runs nothing. Only Run it
// starts a workflow, and each save there waits for a person.
import { useEffect, useId, useRef, useState } from "react";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { humanizeInput, sentenceCase } from "../lib/outcomes";
import type { IntentProposal } from "../lib/proposals";
import type {
  ProofReport,
  RequestDraft,
  RequestWorkspace,
  SampleRequest,
  VerticalPackInfo,
} from "../lib/types";
import { Button, Callout, Card, CardHead, Field, Pill } from "./primitives";
import { plural } from "./simple";

const MAX_FILE_BYTES = 10 * 1024 * 1024;
// The engine takes the workspace from the selector, never from the request.
const WORKSPACE_FIELD = "tenant_id";

type Answer<T> = T & { ok: boolean; error?: string };

interface ProposalAnswer {
  status: "ready_for_confirmation" | "clarify" | "refused";
  question?: string;
  error?: string;
  code?: string;
  proposal?: IntentProposal | null;
}

async function base64Of(file: File): Promise<string> {
  const url = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error ?? new Error("The file couldn't be read."));
    reader.readAsDataURL(file);
  });
  return url.slice(url.indexOf(",") + 1);
}

/** "VPN timeout steps" becomes "VPN-timeout-steps.md". */
function docFileName(name: string): string {
  const clean = name.trim().replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "");
  if (!clean) return "";
  return /\.(md|txt)$/i.test(clean) ? clean : `${clean}.md`;
}

function lower(text: string): string {
  // Keeps an abbreviation such as "SOP" as it is.
  return /^[A-Z][a-z]/.test(text) ? text[0].toLowerCase() + text.slice(1) : text;
}

export function RequestWorkbenchPanel({
  onProposal,
  onCheck,
  disabled = false,
}: {
  /** Shows the new proposal in Run it. Returns false when it can't right now. */
  onProposal?: (proposal: IntentProposal) => boolean | void;
  onCheck?: (workflowId: string) => void;
  disabled?: boolean;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [packs, setPacks] = useState<VerticalPackInfo[]>([]);
  const [packId, setPackId] = useState("");
  const [workspaces, setWorkspaces] = useState<RequestWorkspace[]>([]);
  const [workspaceId, setWorkspaceId] = useState("");
  const [adding, setAdding] = useState<"workspace" | "doc" | null>(null);
  const [samples, setSamples] = useState<SampleRequest[]>([]);

  const [text, setText] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [scope, setScope] = useState<Record<string, string>>({});
  const [draft, setDraft] = useState<RequestDraft | null>(null);
  const [reply, setReply] = useState("");
  const [rule, setRule] = useState("");
  const [values, setValues] = useState<Record<string, string>>({});
  const [decided, setDecided] = useState<"approved" | "rejected" | null>(null);
  const [notApproved, setNotApproved] = useState(false);
  const [busy, setBusy] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [report, setReport] = useState<ProofReport | null>(null);
  const [period, setPeriod] = useState(() => new Date().toISOString().slice(0, 7));

  // Goes up on every switch. An answer that started before a switch belongs to
  // the other workspace, so it is dropped and never shown in this one.
  const current = useRef(0);
  const fileInput = useRef<HTMLInputElement>(null);

  const pack = packs.find((item) => item.pack_id === packId) ?? null;
  const workspace = workspaces.find((item) => item.workspace_id === workspaceId) ?? null;
  const locked = disabled || busy !== "";

  /** Forget everything that belongs to one workspace. */
  function clearWork() {
    current.current += 1;
    setText("");
    setFile(null);
    if (fileInput.current) fileInput.current.value = "";
    setScope({});
    setDraft(null);
    setReply("");
    setRule("");
    setValues({});
    setDecided(null);
    setNotApproved(false);
    setBusy("");
    setNotice("");
    setError("");
    setReport(null);
    setAdding(null);
    setSamples([]);
  }

  /** Run one engine call. Its answer is dropped if the workspace changed. */
  async function call<T>(
    label: string,
    command: string,
    params: Record<string, unknown> | (() => Promise<Record<string, unknown>>),
    done: (answer: Answer<T>) => void | Promise<void>,
  ) {
    const started = current.current;
    setBusy(label);
    setNotice("");
    setError("");
    try {
      const given = typeof params === "function" ? await params() : params;
      if (started !== current.current) return;
      const answer = await engineInvoke<Answer<T>>(command, given);
      if (started !== current.current) return;
      await done(answer);
    } catch (reason) {
      if (started === current.current) setError(`OpenAdapt couldn't do that: ${String(reason)}`);
    } finally {
      if (started === current.current) setBusy("");
    }
  }

  async function loadWorkspaces(forPack: string, select?: string) {
    const started = current.current;
    const answer = await engineTry<{ workspaces?: RequestWorkspace[] } | null>(
      CMD.LIST_WORKSPACES,
      { pack_id: forPack },
      null,
    );
    if (started !== current.current || !answer?.workspaces) return;
    const found = answer.workspaces;
    setWorkspaces(found);
    setWorkspaceId((was) => {
      const wanted = select ?? was;
      return found.some((item) => item.workspace_id === wanted)
        ? wanted
        : (found[0]?.workspace_id ?? "");
    });
  }

  useEffect(() => {
    if (!open || packs.length > 0) return;
    void engineTry<{ packs?: VerticalPackInfo[] } | null>(CMD.LIST_VERTICAL_PACKS, {}, null).then(
      (answer) => {
        const found = answer?.packs ?? [];
        if (found.length === 0) {
          setError("The local engine isn't answering. Close this and open it again.");
          return;
        }
        setError("");
        setPacks(found);
        setPackId(found[0].pack_id);
        void loadWorkspaces(found[0].pack_id);
      },
    );
  }, [open, packs.length]);

  function switchPack(next: string) {
    clearWork();
    setPackId(next);
    setWorkspaces([]);
    setWorkspaceId("");
    void loadWorkspaces(next);
  }

  function switchWorkspace(next: string) {
    clearWork();
    setWorkspaceId(next);
  }

  function loadSample() {
    void call<{ workspace_id: string; kb_docs: string[]; sample_requests: SampleRequest[] }>(
      "sample",
      CMD.SEED_WORKSPACE_SANDBOX,
      { pack_id: packId },
      async (answer) => {
        if (!answer.ok) {
          setError(answer.error || "The sample couldn't be loaded.");
          return;
        }
        clearWork();
        const mine = current.current;
        await loadWorkspaces(packId, answer.workspace_id);
        if (mine !== current.current) return;
        setSamples(answer.sample_requests);
        setText(answer.sample_requests[0]?.body ?? "");
        setNotice(
          `Loaded made-up sample data: ${plural(answer.kb_docs.length, "document")} and ${plural(answer.sample_requests.length, "request")}.`,
        );
      },
    );
  }

  function forgetDraft() {
    setDraft(null);
    setReply("");
    setRule("");
    setValues({});
    setDecided(null);
    setNotApproved(false);
  }

  function analyze() {
    if (file && file.size > MAX_FILE_BYTES) {
      setError("That file is over 10 MB. Attach a smaller one, or paste the part that matters.");
      return;
    }
    const attached = file;
    forgetDraft();
    void call<RequestDraft>(
      "analyze",
      CMD.ANALYZE_WORK_REQUEST,
      async () => ({
        workspace_id: workspaceId,
        pack_id: packId,
        text,
        scope: Object.fromEntries(Object.entries(scope).filter(([, value]) => value.trim())),
        ...(attached
          ? { document_name: attached.name, document_base64: await base64Of(attached) }
          : {}),
      }),
      (answer) => {
        if (!answer.ok) {
          setError(answer.error || "OpenAdapt couldn't read that request.");
          return;
        }
        setDraft(answer);
        setReply(answer.client_reply);
        setValues(
          Object.fromEntries(
            answer.workflow_inputs.map((input) => [
              input.name,
              answer.extracted_params[input.name] ?? "",
            ]),
          ),
        );
      },
    );
  }

  function decide(decision: "approved" | "rejected") {
    if (!draft) return;
    void call<{ learned_rule_saved?: string | null }>(
      decision,
      CMD.APPROVE_WORK_DRAFT,
      {
        // The draft's own workspace, not whatever is selected.
        workspace_id: draft.workspace_id,
        draft_id: draft.draft_id,
        decision,
        original_reply: draft.client_reply,
        final_reply: reply,
        ...(decision === "approved" && rule.trim() ? { learned_rule: rule.trim() } : {}),
      },
      (answer) => {
        if (!answer.ok) {
          setError(answer.error || "OpenAdapt couldn't save that.");
          return;
        }
        setDecided(decision);
        setRule("");
        setNotice(
          decision === "rejected"
            ? "Draft rejected. Nothing was sent."
            : answer.learned_rule_saved
              ? `Saved the draft and the rule "${answer.learned_rule_saved}". Nothing was sent.`
              : "Saved the draft. Nothing was sent.",
        );
      },
    );
  }

  function loadIntoRunIt() {
    if (!draft) return;
    setNotApproved(false);
    void call<ProposalAnswer>(
      "propose",
      CMD.CREATE_WORK_PROPOSAL,
      {
        workspace_id: draft.workspace_id,
        draft_id: draft.draft_id,
        // Every input, an empty one as an empty value, so none is guessed.
        params: values,
      },
      (answer) => {
        if (answer.status === "ready_for_confirmation" && answer.proposal) {
          const shown = onProposal?.(answer.proposal);
          if (shown === false) {
            setNotice("Run it is busy, so this run is waiting for you under Tasks.");
          }
          return;
        }
        setNotApproved(answer.code === "not_approved");
        setError(answer.question || answer.error || "OpenAdapt couldn't prepare that run.");
      },
    );
  }

  function exportReport() {
    setReport(null);
    void call<ProofReport>(
      "report",
      CMD.EXPORT_RECEIPT_PROOF_REPORT,
      { workspace_id: workspaceId, period },
      (answer) => {
        if (answer.ok) setReport(answer);
        else setError(answer.error || "OpenAdapt couldn't make the report.");
      },
    );
  }

  const request = lower(pack?.request_noun ?? "Request");
  const place = lower(pack?.workspace_noun ?? "Workspace");
  const documents = pack?.kb_noun ?? "Documents";

  return (
    <Card>
      <CardHead
        title="Start from a request"
        sub="Paste a request or attach its file. OpenAdapt drafts a reply from your own documents and finds a saved workflow. It sends nothing, and nothing runs until you start it."
      />
      <div className="row">
        <Button size="sm" aria-expanded={open} onClick={() => setOpen((was) => !was)}>
          {open ? "Hide" : "Open"}
        </Button>
      </div>

      {open && !pack && error && <Callout tone="warn">{error}</Callout>}
      {open && pack && (
        <div className="stack">
          <div className="row">
            <Field label="Kind of work" htmlFor={`${id}-pack`}>
              <select
                id={`${id}-pack`}
                className="input"
                value={packId}
                disabled={disabled}
                onChange={(event) => switchPack(event.target.value)}
              >
                {packs.map((item) => (
                  <option key={item.pack_id} value={item.pack_id}>
                    {item.display_name}
                  </option>
                ))}
              </select>
            </Field>
            <Field label={pack.workspace_noun} htmlFor={`${id}-workspace`}>
              <select
                id={`${id}-workspace`}
                className="input"
                value={workspaceId}
                disabled={disabled || workspaces.length === 0}
                onChange={(event) => switchWorkspace(event.target.value)}
              >
                {workspaces.length === 0 && <option value="">None yet</option>}
                {workspaces.map((item) => (
                  <option key={item.workspace_id} value={item.workspace_id}>
                    {item.display_name}
                  </option>
                ))}
              </select>
            </Field>
          </div>
          <div className="row">
            <Button
              size="sm"
              disabled={locked}
              onClick={() => setAdding(adding === "workspace" ? null : "workspace")}
            >
              + New workspace
            </Button>
            <Button
              size="sm"
              disabled={locked || !workspace}
              onClick={() => setAdding(adding === "doc" ? null : "doc")}
            >
              + Add runbook / SOP
            </Button>
            <Button size="sm" disabled={locked} onClick={loadSample}>
              Load sample data
            </Button>
          </div>
          {workspace && (
            <p className="simple-sub">
              {documents}: {workspace.kb_doc_count ?? 0}. Saved rules:{" "}
              {workspace.learned_rule_count ?? 0}. Each {place} keeps its own.
            </p>
          )}

          {adding === "workspace" && (
            <NewWorkspaceForm
              noun={pack.workspace_noun}
              busy={locked}
              onCancel={() => setAdding(null)}
              onSave={(name, domains) =>
                void call<{ workspace: RequestWorkspace }>(
                  "workspace",
                  CMD.CREATE_WORKSPACE,
                  { display_name: name, pack_id: packId, allowed_domains: domains },
                  async (answer) => {
                    if (!answer.ok) {
                      setError(answer.error || "OpenAdapt couldn't make that workspace.");
                      return;
                    }
                    clearWork();
                    const mine = current.current;
                    await loadWorkspaces(packId, answer.workspace.workspace_id);
                    if (mine !== current.current) return;
                    setNotice(`Made ${answer.workspace.display_name}.`);
                  },
                )
              }
            />
          )}
          {adding === "doc" && workspace && (
            <NewDocumentForm
              key={workspaceId}
              place={workspace.display_name}
              busy={locked}
              onCancel={() => setAdding(null)}
              onSave={(filename, content) =>
                void call<{ filename: string }>(
                  "doc",
                  CMD.UPSERT_WORKSPACE_KB_DOC,
                  { workspace_id: workspaceId, filename, content },
                  async (answer) => {
                    if (!answer.ok) {
                      setError(answer.error || "OpenAdapt couldn't save that document.");
                      return;
                    }
                    setAdding(null);
                    setNotice(`Saved ${answer.filename} for ${workspace.display_name}.`);
                    await loadWorkspaces(packId);
                  },
                )
              }
            />
          )}

          {!workspace && (
            <p className="simple-sub">Make a {place} first, or load the sample data.</p>
          )}
          {workspace && (
            <>
              {samples.length > 0 && (
                <div className="row">
                  {samples.map((sample) => (
                    <Button
                      key={sample.id}
                      size="sm"
                      disabled={locked}
                      onClick={() => {
                        forgetDraft();
                        setText(sample.body);
                      }}
                    >
                      {sample.title}
                    </Button>
                  ))}
                </div>
              )}
              <Field label={`${pack.request_noun} text`} htmlFor={`${id}-text`}>
                <textarea
                  id={`${id}-text`}
                  className="input"
                  rows={6}
                  value={text}
                  disabled={locked}
                  placeholder={`Paste the ${request} here`}
                  onChange={(event) => setText(event.target.value)}
                />
              </Field>
              <Field
                label="Or attach a file"
                hint="A PDF with text in it, or a .txt, .md or .eml file, up to 10 MB. It is read on this computer. Scanned pages aren't read."
                htmlFor={`${id}-file`}
              >
                <input
                  id={`${id}-file`}
                  ref={fileInput}
                  className="input"
                  type="file"
                  accept=".pdf,.txt,.md,.eml"
                  disabled={locked}
                  onChange={(event) => setFile(event.target.files?.[0] ?? null)}
                />
              </Field>
              <div className="row">
                {pack.scope_schema
                  .filter((field) => field.name !== WORKSPACE_FIELD)
                  .map((field) => (
                    <Field
                      key={field.name}
                      label={`${field.label} (optional)`}
                      htmlFor={`${id}-scope-${field.name}`}
                    >
                      <input
                        id={`${id}-scope-${field.name}`}
                        className="input"
                        value={scope[field.name] ?? ""}
                        disabled={locked}
                        placeholder="Found in the request"
                        onChange={(event) =>
                          setScope({ ...scope, [field.name]: event.target.value })
                        }
                      />
                    </Field>
                  ))}
              </div>
              <div className="row">
                <Button
                  size="sm"
                  variant="primary"
                  disabled={locked || (!text.trim() && !file)}
                  onClick={analyze}
                >
                  {busy === "analyze" ? "Analyzing..." : "Analyze & match"}
                </Button>
              </div>
            </>
          )}

          {draft && (
            <section className="stack" aria-label="Draft and matched workflow">
              <div className="row">
                <Pill tone={draft.generation_mode === "model" ? "ok" : "warn"}>
                  {draft.generation_mode === "model" ? "Model" : "Template fallback"}
                </Pill>
                <Pill>{draft.category}</Pill>
              </div>
              {draft.generation_note && <p className="simple-sub">{draft.generation_note}</p>}

              {draft.flagged_instructions.length > 0 && (
                <Callout tone="warn" title={`This ${request} contains instructions`}>
                  Read these lines before you run anything. OpenAdapt treats them as text and
                  doesn&apos;t follow them.
                  <ul>
                    {draft.flagged_instructions.map((line) => (
                      <li key={line}>{line}</li>
                    ))}
                  </ul>
                </Callout>
              )}
              {draft.domain_warnings.length > 0 && (
                <Callout tone="warn" title={`An address is outside this ${place}'s domains`}>
                  <ul>
                    {draft.domain_warnings.map((line) => (
                      <li key={line}>{line}</li>
                    ))}
                  </ul>
                </Callout>
              )}
              {draft.domain_check === "not_set_up" && (
                <p className="simple-sub">
                  Addresses weren&apos;t checked, because this {place} has no domains listed.
                </p>
              )}

              {pack.scope_schema.some(
                (field) => field.name !== WORKSPACE_FIELD && draft.scope[field.name],
              ) && (
                <p className="input-chips">
                  {pack.scope_schema
                    .filter((field) => field.name !== WORKSPACE_FIELD && draft.scope[field.name])
                    .map((field) => (
                      <span className="chip-plain" key={field.name}>
                        {field.label}: {draft.scope[field.name]}
                      </span>
                    ))}
                </p>
              )}

              <h3>Draft text</h3>
              {draft.outputs.map((output) =>
                output.role === "external_reply" ? (
                  <Field
                    key={output.name}
                    label={`${output.label} (you can edit this)`}
                    htmlFor={`${id}-reply`}
                  >
                    <textarea
                      id={`${id}-reply`}
                      className="input"
                      rows={6}
                      value={reply}
                      disabled={locked || decided !== null}
                      onChange={(event) => setReply(event.target.value)}
                    />
                  </Field>
                ) : output.role === "category" || output.value.length === 0 ? null : (
                  <div key={output.name}>
                    <strong>
                      {output.label}
                      {output.audience === "internal" && !/internal/i.test(output.label) && " (internal)"}
                    </strong>
                    {Array.isArray(output.value) ? (
                      <ol>
                        {output.value.map((line, index) => (
                          <li key={index}>{line}</li>
                        ))}
                      </ol>
                    ) : (
                      <p style={{ whiteSpace: "pre-wrap" }}>{output.value}</p>
                    )}
                  </div>
                ),
              )}
              <div>
                <strong>Sources from this {place}</strong>
                {draft.citations.length === 0 ? (
                  <p className="simple-sub">No saved document matched.</p>
                ) : (
                  <ul>
                    {draft.citations.map((citation) => (
                      <li key={citation.chunk_id}>
                        <span className="mono">
                          {citation.source_file}, lines {citation.line_start} to{" "}
                          {citation.line_end}
                        </span>{" "}
                        ({citation.heading})
                        <blockquote style={{ whiteSpace: "pre-wrap" }}>
                          {citation.snippet}
                        </blockquote>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              {decided === null ? (
                <>
                  <Field
                    label={`Rule to remember for this ${place} (optional)`}
                    hint="Used in later drafts and internal notes. It is never put in a reply."
                    htmlFor={`${id}-rule`}
                  >
                    <input
                      id={`${id}-rule`}
                      className="input"
                      value={rule}
                      disabled={locked}
                      onChange={(event) => setRule(event.target.value)}
                    />
                  </Field>
                  <p className="simple-sub">
                    Approving saves this text and the rule on this computer. It doesn&apos;t send
                    anything or run anything.
                  </p>
                  <div className="row">
                    <Button
                      size="sm"
                      disabled={locked || !reply.trim()}
                      onClick={() => decide("approved")}
                    >
                      Approve draft text
                    </Button>
                    <Button size="sm" disabled={locked} onClick={() => decide("rejected")}>
                      Reject draft
                    </Button>
                  </div>
                </>
              ) : (
                <p className="simple-sub">
                  {decided === "approved" ? "Draft approved and saved." : "Draft rejected."}
                </p>
              )}

              <h3>Workflow</h3>
              {draft.matched_workflow_id ? (
                <>
                  <div className="row">
                    <strong>{draft.matched_workflow_name}</strong>
                    <Pill>
                      {draft.match_mode === "model" ? "Matched by model" : "Matched by keywords"}
                    </Pill>
                  </div>
                  {draft.match_reason && <p className="simple-sub">{draft.match_reason}</p>}
                  {draft.workflow_inputs.map((input) => {
                    const label = `${sentenceCase(humanizeInput(input.name))}${input.required ? "" : " (optional)"}`;
                    const field = {
                      id: `${id}-value-${input.name}`,
                      className: "input",
                      value: values[input.name] ?? "",
                      disabled: locked,
                      onChange: (event: { target: { value: string } }) =>
                        setValues({ ...values, [input.name]: event.target.value }),
                    };
                    return (
                      <Field key={input.name} label={label} htmlFor={field.id}>
                        {input.choices.length > 0 ? (
                          <select {...field}>
                            <option value="">Choose one</option>
                            {/* Keep a value from the request visible even when
                                it isn't a choice, so the person can see it. */}
                            {[
                              ...input.choices,
                              ...(field.value && !input.choices.includes(field.value)
                                ? [field.value]
                                : []),
                            ].map((choice) => (
                              <option key={choice} value={choice}>
                                {choice}
                              </option>
                            ))}
                          </select>
                        ) : (
                          <input {...field} />
                        )}
                      </Field>
                    );
                  })}
                  <p className="simple-sub">
                    This opens the workflow in Run it with these values and replaces any values
                    there. You check them and start the run there.
                  </p>
                  <div className="row">
                    <Button
                      size="sm"
                      variant="primary"
                      disabled={locked}
                      onClick={loadIntoRunIt}
                    >
                      {busy === "propose" ? "Loading..." : "Load into Run it"}
                    </Button>
                    {notApproved && onCheck && (
                      <Button size="sm" onClick={() => onCheck(draft.matched_workflow_id!)}>
                        Check it
                      </Button>
                    )}
                  </div>
                </>
              ) : (
                <p className="simple-sub">
                  {draft.match_reason || "No saved workflow matched this request."}
                </p>
              )}
            </section>
          )}

          {error && (
            <div className="notice warn" role="alert">
              <span>{error}</span>
            </div>
          )}
          {notice && (
            <p className="simple-sub" role="status">
              {notice}
            </p>
          )}

          {workspace && (
            <details className="technical">
              <summary>Receipt proof report</summary>
              <div className="technical-body">
                <Field
                  label="Month (UTC)"
                  hint="Counts runs started from this workspace's requests. It holds no request text, names or screenshots."
                  htmlFor={`${id}-period`}
                >
                  <input
                    id={`${id}-period`}
                    className="input"
                    type="month"
                    placeholder="YYYY-MM"
                    value={period}
                    disabled={locked}
                    onChange={(event) => setPeriod(event.target.value)}
                  />
                </Field>
                <Button size="sm" disabled={locked || !period} onClick={exportReport}>
                  Export receipt proof report (zero-PHI)
                </Button>
                {report && <ReportResult report={report} />}
              </div>
            </details>
          )}
        </div>
      )}
    </Card>
  );
}

function ReportResult({ report }: { report: ProofReport }) {
  const { runs, draft_activity: drafts, pauses_note: note } = report.summary;
  return (
    <Callout tone="info" title="Report saved">
      <ul>
        <li>
          Verified runs: {runs.verified} of {runs.total}
        </li>
        {runs.evidence_conflicts > 0 && (
          <li>
            Runs whose records disagree, not counted as verified: {runs.evidence_conflicts}
          </li>
        )}
        <li>
          Drafts approved: {drafts.drafts_approved} of {drafts.drafts_generated}. A draft is not a
          run.
        </li>
        <li>Pauses for calls: {runs.call_pauses ?? "not measured"}</li>
      </ul>
      {note && <p>{note}</p>}
      <p>
        Web page: <span className="mono">{report.html_path}</span>
      </p>
      <p>
        Data: <span className="mono">{report.json_path}</span>
      </p>
    </Callout>
  );
}

function NewWorkspaceForm({
  noun,
  busy,
  onSave,
  onCancel,
}: {
  noun: string;
  busy: boolean;
  onSave: (name: string, domains: string[]) => void;
  onCancel: () => void;
}) {
  const id = useId();
  const [name, setName] = useState("");
  const [domains, setDomains] = useState("");
  return (
    <form
      className="stack"
      aria-label="New workspace"
      onSubmit={(event) => {
        event.preventDefault();
        onSave(name.trim(), domains.split(/[\s,]+/).filter(Boolean));
      }}
    >
      <Field label={`${noun} name`} htmlFor={`${id}-name`}>
        <input
          id={`${id}-name`}
          className="input"
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </Field>
      <Field
        label="Its email and web domains (optional)"
        hint="For example, acme.example. OpenAdapt warns you when a request has an address outside these."
        htmlFor={`${id}-domains`}
      >
        <input
          id={`${id}-domains`}
          className="input"
          value={domains}
          spellCheck={false}
          onChange={(event) => setDomains(event.target.value)}
        />
      </Field>
      <div className="row">
        <Button size="sm" variant="primary" type="submit" disabled={busy || !name.trim()}>
          Create workspace
        </Button>
        <Button size="sm" type="button" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </form>
  );
}

function NewDocumentForm({
  place,
  busy,
  onSave,
  onCancel,
}: {
  place: string;
  busy: boolean;
  onSave: (filename: string, content: string) => void;
  onCancel: () => void;
}) {
  const id = useId();
  const [name, setName] = useState("");
  const [content, setContent] = useState("");
  const filename = docFileName(name);
  return (
    <form
      className="stack"
      aria-label="Add a document"
      onSubmit={(event) => {
        event.preventDefault();
        onSave(filename, content);
      }}
    >
      <Field
        label="Document name"
        hint={
          filename
            ? `Saved as ${filename} for ${place} only. A document with the same name is replaced.`
            : `Saved for ${place} only.`
        }
        htmlFor={`${id}-name`}
      >
        <input
          id={`${id}-name`}
          className="input"
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </Field>
      <Field label="Document text" htmlFor={`${id}-content`}>
        <textarea
          id={`${id}-content`}
          className="input"
          rows={6}
          value={content}
          onChange={(event) => setContent(event.target.value)}
        />
      </Field>
      <Field label="Or open a .md or .txt file" htmlFor={`${id}-file`}>
        <input
          id={`${id}-file`}
          className="input"
          type="file"
          accept=".md,.txt"
          onChange={(event) => {
            const chosen = event.target.files?.[0];
            if (!chosen) return;
            void chosen.text().then((body) => {
              setName(chosen.name);
              setContent(body);
            });
          }}
        />
      </Field>
      <div className="row">
        <Button
          size="sm"
          variant="primary"
          type="submit"
          disabled={busy || !filename || !content.trim()}
        >
          Save document
        </Button>
        <Button size="sm" type="button" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </form>
  );
}
