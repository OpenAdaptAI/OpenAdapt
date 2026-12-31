// Run it: give a checked task a list of items and watch it work through them.
//
// Items run one at a time through the local engine's run_item command, which
// passes each item's values to Flow in a private file and records the result.
// The batch stops when an item's save may have gone through, because nothing
// may run blindly after an uncertain save. It also stops when a person took
// over, a call started, or Flow marked the stop as a safety halt. Flow marks
// most failed steps that way (a missing button, a wrong record), so in practice
// the list goes on only after an item that never started or a stop without the
// mark. Every stopped item goes to Needs you.
//
// With "Only ask a person about problems" on for this computer, any item that
// needs a person stops the list there, so nothing after a problem runs until a
// person has seen it. Continuing a paused list needs the engine to hold the
// list (not built yet), so the rest of the items run as a new list.
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { onlyProblemsComeToYou } from "../lib/approvalMode";
import { INTERRUPTED_BECAUSE } from "../lib/attention";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { humanizeInput, plainResult, resultCopy, sentenceCase } from "../lib/outcomes";
import { parseItems, type ParsedItem } from "../lib/parseItems";
import {
  PROPOSAL_DOES,
  proposalValues,
  recordCode,
  timeOfDay,
  useExpired,
  type IntentProposal,
} from "../lib/proposals";
import type {
  ApprovalModeState,
  ExecutionTarget,
  InterruptedKind,
  QualificationParameter,
  RunItemResponse,
  TaskInputs,
  Workflow,
} from "../lib/types";
import { ExecutionTargetForm, TARGETS } from "../ui/ExecutionTargetForm";
import { RequestWorkbenchPanel } from "../ui/RequestWorkbenchPanel";
import { Button, Callout, Field, SegControl } from "../ui/primitives";
import {
  Icon,
  PageHead,
  Status,
  iconForTone,
  plural,
} from "../ui/simple";

type Source = "paste" | "file" | "one";

type ItemState =
  | { state: "waiting" }
  | { state: "running" }
  | { state: "not_run" }
  | { state: "skipped"; reason: string }
  | {
      state: "finished";
      key: ReturnType<typeof plainResult>["key"];
      nothingWritten: boolean;
      /** The item waits for a person, even when its result is done and checked. */
      needsPerson: boolean;
    }
  | { state: "refused"; reason: string };

/** Why the rest of the list mustn't run after this item, or null. */
function stopsTheList(response: RunItemResponse): string | null {
  const kind = response.item?.halt_kind;
  if (kind && kind in INTERRUPTED_BECAUSE) {
    return INTERRUPTED_BECAUSE[kind as InterruptedKind];
  }
  return response.report?.safety_halt
    ? "OpenAdapt couldn't safely go on with this item."
    : null;
}

function targetSummary(target: ExecutionTarget | null): string {
  if (!target) return "Not set";
  const label = TARGETS[target.backend]?.label ?? target.backend;
  const where =
    target.url ||
    target.macos_app ||
    target.linux_app ||
    target.rdp_host ||
    target.rdp_window ||
    target.rdp_window_title ||
    target.agent_url ||
    "";
  return where ? `${label}: ${where}` : label;
}

export function RunIt({
  workflowId,
  onCheck,
  onNeedsYou,
  onResults,
  onRunningChange,
  onSwitchWorkflow,
  proposal,
}: {
  workflowId: string;
  onCheck: (workflowId: string) => void;
  onNeedsYou: () => void;
  onResults: () => void;
  onRunningChange?: (running: boolean) => void;
  onSwitchWorkflow?: (workflowId: string) => void;
  /** A proposed run, for the person to check. Nothing starts by itself. */
  proposal?: IntentProposal;
}) {
  const idPrefix = useId();
  const [workflow, setWorkflow] = useState<Workflow | null>(null);
  const [inputs, setInputs] = useState<QualificationParameter[] | null>(null);
  // Values Check it said are the same on every item. The engine fills them
  // in; Run it doesn't ask for them.
  const [fixed, setFixed] = useState<Record<string, string>>({});
  const [loadError, setLoadError] = useState("");
  const [target, setTarget] = useState<ExecutionTarget | null>(null);
  const [deploymentConfig, setDeploymentConfig] = useState("");
  const [source, setSource] = useState<Source>("paste");
  const [pasted, setPasted] = useState("");
  const [fileName, setFileName] = useState("");
  const [single, setSingle] = useState<Record<string, string>>({});
  // While a proposal is open, its values are shown as proposed and can't be
  // edited, so what the person reads is what the engine checks and runs.
  const [openProposal, setOpenProposal] = useState<IntentProposal | null>(proposal ?? null);
  const [openRecord, setOpenRecord] = useState("");
  const [proposalError, setProposalError] = useState("");
  const expired = useExpired(openProposal);
  const [warningsRead, setWarningsRead] = useState(false);
  // The workflow whose inputs and target are on screen. Nothing runs while it
  // differs from ``workflowId``.
  const [loadedFor, setLoadedFor] = useState("");
  const [states, setStates] = useState<ItemState[]>([]);
  const [running, setRunning] = useState(false);
  const [finished, setFinished] = useState(false);
  const [batchNote, setBatchNote] = useState("");
  const [mode, setMode] = useState<ApprovalModeState | null>(null);
  const [stoppedAt, setStoppedAt] = useState<number | null>(null);
  const stopRequested = useRef(false);
  // Read by a proposal that arrives after a list has started.
  const runningNow = useRef(false);
  const onlyProblems = onlyProblemsComeToYou(mode);

  useEffect(() => {
    let stale = false;
    // Nothing of the workflow that was open before may carry over.
    setWorkflow(null);
    setInputs(null);
    setFixed({});
    setTarget(null);
    setLoadError("");
    setDeploymentConfig("");
    void (async () => {
      const [list, details, approval] = await Promise.all([
        engineTry<Workflow[]>(CMD.GET_WORKFLOWS, {}, []),
        engineTry<TaskInputs>(
          CMD.GET_TASK_INPUTS,
          { workflow_id: workflowId },
          { ok: false, workflow_id: workflowId, error: "The local engine isn't answering." },
        ),
        engineTry<ApprovalModeState | null>(
          CMD.GET_APPROVAL_MODE,
          { workflow_id: workflowId },
          null,
        ),
      ]);
      if (stale) return;
      setLoadedFor(workflowId);
      setMode(approval && approval.ok ? approval : null);
      const wfList = Array.isArray(list) ? list : [];
      setWorkflow(wfList.find((item) => item.id === workflowId) ?? null);
      if (!details.ok) {
        setLoadError(details.error || "Desktop couldn't read this workflow's inputs.");
        setInputs([]);
        return;
      }
      const same = details.fixed_values ?? {};
      setFixed(same);
      setInputs((details.inputs ?? []).filter((item) => !item.secret && !(item.name in same)));
      setTarget(details.target ?? { backend: "web" });
    })();
    return () => {
      stale = true;
    };
  }, [workflowId]);

  // A new proposal from outside replaces the one on screen. Losing the prop
  // when the screen switches workflow doesn't close the open one.
  const proposalId = proposal?.proposal_id;
  useEffect(() => {
    if (proposal && proposalId !== openProposal?.proposal_id) showProposal(proposal);
  }, [proposalId]);

  useEffect(() => {
    onRunningChange?.(running);
  }, [running, onRunningChange]);

  const declared = inputs ?? [];
  const parsed = useMemo(() => {
    if (openProposal) {
      // One reviewed proposal is one item, even with nothing left to fill in.
      return {
        items: [{ position: 0, values: proposalValues(openProposal), problems: [] as string[] }],
        header: false,
        error: null,
        ignored: [],
      };
    }
    if (source === "one") {
      // Every input is sent, an empty field as an explicit empty value. An
      // omitted input would make the task type the value from its recording.
      const values: Record<string, string> = {};
      for (const input of declared) {
        values[input.name] = single[input.name] ?? "";
      }
      const problems = declared
        .filter((input) => input.required && !(values[input.name] ?? "").trim())
        .map((input) => `No ${humanizeInput(input.name)}`);
      const touched = Object.values(values).some((value) => value !== "");
      return {
        items: touched ? [{ position: 0, values, problems }] : [],
        header: false,
        error: null,
        ignored: [],
      };
    }
    return parseItems(pasted, declared);
  }, [openProposal, source, pasted, single, declared]);

  const ready = parsed.items.filter((item) => item.problems.length === 0);
  const blocked = Boolean(workflow?.blocked);
  const fromRequest = openProposal?.source === "work_request";
  const warnings = openProposal?.warnings ?? [];
  const notReady = workflow !== null && workflow.readiness !== "ready";
  const canRun =
    !running &&
    !finished &&
    loadedFor === workflowId &&
    ready.length > 0 &&
    !blocked &&
    !notReady &&
    target !== null &&
    !parsed.error &&
    !(
      openProposal &&
      (expired ||
        openProposal.workflow_id !== workflowId ||
        (warnings.length > 0 && !warningsRead) ||
        (openProposal.record_sha256 && !openRecord.trim()))
    );

  async function readFile(file: File) {
    setFileName(file.name);
    const text = await file.text();
    setPasted(text);
  }

  async function runAll() {
    if (!canRun || !target) return;
    stopRequested.current = false;
    runningNow.current = true;
    setRunning(true);
    setFinished(false);
    setBatchNote("");
    setStoppedAt(null);
    setProposalError("");
    let recordNotConfirmed = false;
    const batchId = `batch-${Date.now().toString(36)}`;
    const next: ItemState[] = parsed.items.map((item) =>
      item.problems.length
        ? { state: "skipped", reason: item.problems.join(", ") }
        : { state: "waiting" },
    );
    setStates([...next]);
    try {
      for (const item of parsed.items) {
        if (item.problems.length) continue;
        if (stopRequested.current) {
          setBatchNote("Stopped after the item that was running. The rest didn't run.");
          break;
        }
        next[item.position] = { state: "running" };
        setStates([...next]);
        const params: Record<string, unknown> = {
          workflow_id: workflowId,
          inputs: item.values,
          target,
          batch_id: batchId,
          position: item.position,
        };
        if (deploymentConfig.trim()) params.deployment_config = deploymentConfig.trim();
        if (openProposal) {
          // The engine checks the proposal again and uses it up as it starts.
          params.proposal_id = openProposal.proposal_id;
          if (openProposal.record_sha256) params.open_record = openRecord;
          if (warnings.length > 0) params.warnings_read = warningsRead;
        }
        let response: RunItemResponse;
        try {
          response = await engineInvoke<RunItemResponse>(CMD.RUN_ITEM, params);
        } catch (error) {
          // The engine call failed after it may have started the run. Treat
          // the item as a record to check and stop the batch.
          next[item.position] = {
            state: "finished",
            key: "check_record",
            nothingWritten: false,
            needsPerson: true,
          };
          setStates([...next]);
          setBatchNote(
            `OpenAdapt lost track of item ${item.position + 1} (${String(error)}). Check that record before you run more.`,
          );
          break;
        }
        if (response.proposal_open) {
          recordNotConfirmed = true;
          setProposalError(response.error || "Check which record is open.");
          break;
        }
        if (response.pre_action_refusal || !response.item) {
          next[item.position] = {
            state: "refused",
            reason: response.error || "OpenAdapt didn't start this item.",
          };
          setStates([...next]);
          if (/may have gone through/i.test(response.error ?? "")) {
            setBatchNote(response.error ?? "");
            break;
          }
          continue;
        }
        const plain = plainResult(
          response.item.execution_outcome,
          response.item.transaction_outcome ?? null,
          { preActionRefusal: response.item.result === "did_not_start" },
        );
        const needsPerson = response.item.status !== "done";
        next[item.position] = {
          state: "finished",
          key: plain.key,
          nothingWritten: plain.nothingWritten,
          needsPerson,
        };
        setStates([...next]);
        if (
          response.item.approval?.mode === "each_item" &&
          response.item.approval?.decision === "approval_required"
        ) {
          // Nobody answered: the next items would only wait the same way.
          setStoppedAt(item.position);
          setBatchNote(
            `Nobody approved the save for item ${item.position + 1} in time, so OpenAdapt stopped the list there. Nothing was saved for that item. Run the rest as a new list when you're at the computer.`,
          );
          break;
        }
        const because = stopsTheList(response);
        if (because && plain.nothingWritten) {
          setStoppedAt(item.position);
          setBatchNote(
            `${because} OpenAdapt stopped the list at item ${item.position + 1}. Nothing was saved for that item. Answer it in Needs you, then run the items after it as a new list.`,
          );
          break;
        }
        if (onlyProblems && needsPerson) {
          // With the switch on, any item that needs a person stops the list.
          const label = response.item.label ? ` (${response.item.label})` : "";
          setStoppedAt(item.position);
          setBatchNote(
            `Item ${item.position + 1}${label} needs you, so OpenAdapt stopped the list there. Answer it in Needs you, then run the items after it as a new list.`,
          );
          break;
        }
        if (plain.key !== "done_checked" && !plain.nothingWritten) {
          setBatchNote(
            `The save for item ${item.position + 1} may have gone through. OpenAdapt stopped the list so a person can check that record first.`,
          );
          break;
        }
      }
    } finally {
      setStates(
        recordNotConfirmed
          ? []
          : next.map((state): ItemState =>
              state.state === "waiting" || state.state === "running"
                ? { state: "not_run" }
                : state,
            ),
      );
      runningNow.current = false;
      setRunning(false);
      setFinished(!recordNotConfirmed);
    }
  }

  /** Put a proposal on screen in place of whatever was there. */
  function showProposal(next: IntentProposal) {
    startNewList();
    setOpenProposal(next);
  }

  /** The request panel made a proposal. False when a list is running. */
  function takeProposal(next: IntentProposal): boolean {
    if (runningNow.current || (next.workflow_id !== workflowId && !onSwitchWorkflow)) return false;
    showProposal(next);
    if (next.workflow_id !== workflowId) onSwitchWorkflow?.(next.workflow_id);
    return true;
  }

  /** Go back to the request, where the values can be changed and loaded again.
   *  They don't become a plain list, which would lose the request's warnings
   *  and its workspace. */
  function backToRequest() {
    if (openProposal) {
      // If this fails, the proposal still can't start without a person, and it
      // expires.
      void engineTry(CMD.DISMISS_INTENT_PROPOSAL, { proposal_id: openProposal.proposal_id }, null);
    }
    startNewList();
  }

  /** Close the proposal and go on with its values as the person's own list. */
  async function editValues() {
    if (!openProposal) return;
    setProposalError("");
    try {
      await engineInvoke(CMD.DISMISS_INTENT_PROPOSAL, { proposal_id: openProposal.proposal_id });
    } catch (error) {
      setProposalError(`OpenAdapt couldn't close the proposal: ${String(error)}`);
      return;
    }
    setSource("one");
    setSingle(proposalValues(openProposal));
    setOpenProposal(null);
  }

  // A finished list never runs again as it stands: its done items are already
  // saved, and its stopped items wait in Needs you. Running it again would
  // enter the same items twice, so the next step is a new list.
  function startNewList() {
    setPasted("");
    setFileName("");
    setSingle({});
    setStates([]);
    setFinished(false);
    setBatchNote("");
    setStoppedAt(null);
    setOpenProposal(null);
    setOpenRecord("");
    setWarningsRead(false);
    setProposalError("");
  }

  const done = states.filter((item) => item.state === "finished" && item.key === "done_checked").length;
  const needYou = states.filter((item) => item.state === "finished" && item.needsPerson).length;
  const notRun = states.filter(
    (item) =>
      item.state === "refused" ||
      item.state === "skipped" ||
      item.state === "not_run" ||
      (!running && item.state === "waiting"),
  ).length;
  const attempted = states.filter((item) => item.state === "finished").length;

  const sources = [
    { value: "paste" as const, label: "Paste a list" },
    { value: "file" as const, label: "Open a spreadsheet" },
    { value: "one" as const, label: "Type one" },
  ];

  return (
    <div className="content simple">
      <PageHead
        title={workflow ? `Run: ${workflow.name}` : "Run it"}
        sub={
          onlyProblems
            ? "Only problems come to you. OpenAdapt saves each item without asking first, reads the record back, and stops the list at the first item that needs you."
            : "Give OpenAdapt the items to work on. It does them one at a time. Before each save, it shows you the filled form and waits for you to approve. After it saves, it checks the record, and it stops to ask you when something doesn't match."
        }
      />

      {loadError && (
        <Callout tone="warn" title="Desktop couldn't read this workflow">
          {loadError}
        </Callout>
      )}
      {notReady && (
        <Callout tone="info" title="Check this workflow first">
          OpenAdapt runs a workflow on real items only after it's checked and
          approved.
          <div className="callout-actions">
            <Button size="sm" variant="primary" onClick={() => onCheck(workflowId)}>
              Check it
            </Button>
          </div>
        </Callout>
      )}
      {blocked && (
        <Callout tone="warn" title="Check a record before running more">
          A save from an earlier item may have gone through. Look at that
          record and answer it in Needs you. Then come back here.
          <div className="callout-actions">
            <Button size="sm" onClick={onNeedsYou}>
              Open Needs you
            </Button>
          </div>
        </Callout>
      )}

      {/* Hidden, not removed, while a proposal is open, so the request and its
          draft are still there when the person comes back. */}
      <div hidden={openProposal !== null} style={{ marginBottom: "var(--space-4)" }}>
        <RequestWorkbenchPanel onProposal={takeProposal} onCheck={onCheck} disabled={running} />
      </div>

      <section className="run-panel" aria-labelledby={`${idPrefix}-items`}>
        {openProposal && (
          <div className="proposal-review">
            <h2 id={`${idPrefix}-items`}>
              {fromRequest ? "From your request" : "What your agent proposed"}
            </h2>
            <ul className="write-list" aria-label="Values this run will use">
              {Object.entries(proposalValues(openProposal)).map(([name, value]) => (
                <li key={name}>
                  {sentenceCase(humanizeInput(name))}: <strong>{value || "(empty)"}</strong>
                  {name in fixed && " (same on every item)"}
                </li>
              ))}
              {Object.keys(openProposal.params).length === 0 && (
                <li>This workflow has no values to fill in.</li>
              )}
            </ul>
            {/* Only while it waits for a start. After that, the run's own
                status and summary say what happened. */}
            {!running && !finished && (
              <p className="simple-sub">
                {PROPOSAL_DOES[openProposal.authority]} Nothing has run.
                {!expired && ` Expires at ${timeOfDay(openProposal.expires_at)}.`}
              </p>
            )}
            {openProposal.record_sha256 && !finished && (
              <Field
                label="Which record is open now?"
                hint={`Look at the application and type the record's name or number as it shows there. It must match the record this was proposed for (code ${recordCode(openProposal)}).`}
                htmlFor={`${idPrefix}-open-record`}
              >
                <input
                  id={`${idPrefix}-open-record`}
                  className="input"
                  value={openRecord}
                  disabled={running || expired}
                  spellCheck={false}
                  autoComplete="off"
                  onChange={(event) => setOpenRecord(event.target.value)}
                />
              </Field>
            )}
            {expired && !running && !finished && (
              <Callout tone="warn" title="This proposal expired">
                {fromRequest ? "Load it from the request again." : "Ask your agent for it again."}
              </Callout>
            )}
            {warnings.length > 0 && !finished && (
              <Callout tone="warn" title="Read this before you run it">
                <ul>
                  {warnings.map((warning) => (
                    <li key={warning}>{warning}</li>
                  ))}
                </ul>
                <label className="check-row">
                  <input
                    type="checkbox"
                    checked={warningsRead}
                    disabled={running || expired}
                    onChange={(event) => setWarningsRead(event.target.checked)}
                  />
                  <span>I read these and the values are right.</span>
                </label>
              </Callout>
            )}
            {proposalError && (
              <div className="notice warn" role="alert">
                <span>{proposalError}</span>
              </div>
            )}
            {!running && !finished && fromRequest && (
              <Button size="sm" onClick={backToRequest}>
                Close and go back to the request
              </Button>
            )}
            {!running &&
              !finished &&
              !fromRequest &&
              Object.keys(openProposal.params).length > 0 && (
              <Button size="sm" onClick={() => void editValues()}>
                Close the proposal and edit the values
              </Button>
            )}
          </div>
        )}
        {!openProposal && (
          <>
            <div className="run-panel-head">
              <h2 id={`${idPrefix}-items`}>Items</h2>
              <SegControl options={sources} value={source} onChange={setSource} />
            </div>
            {Object.keys(fixed).length > 0 && (
              <p className="input-chips">
                <span>Same on every item:</span>
                {Object.entries(fixed).map(([name, value]) => (
                  <span className="chip-plain" key={name}>
                    {sentenceCase(humanizeInput(name))}: {value}
                  </span>
                ))}
              </p>
            )}
            {declared.length > 0 && (
              <p className="input-chips">
                <span>Each item needs:</span>
                {declared.map((input) => (
                  <span className="chip-plain" key={input.name}>
                    {sentenceCase(humanizeInput(input.name))}
                    {!input.required && <em> (optional)</em>}
                  </span>
                ))}
              </p>
            )}

            {source === "paste" && (
              <Field
                label="Paste rows from a spreadsheet or a list"
                hint="Put the column names in the first row. For a workflow with one value, one item per line is enough."
                htmlFor={`${idPrefix}-paste`}
              >
                <textarea
                  id={`${idPrefix}-paste`}
                  className="input textarea"
                  rows={7}
                  disabled={running || finished}
                  value={pasted}
                  spellCheck={false}
                  placeholder={
                    declared.length
                      ? [
                          declared.map((input) => input.name).join(", "),
                          declared.map((input) => input.example ?? "…").join(", "),
                        ].join("\n")
                      : ""
                  }
                  onChange={(event) => setPasted(event.target.value)}
                />
              </Field>
            )}
            {source === "file" && (
              <Field
                label="Open a spreadsheet"
                hint="Save the sheet as CSV first (File, Save as, CSV). The first row names the columns. The file is read here and isn't uploaded."
                htmlFor={`${idPrefix}-file`}
              >
                <input
                  id={`${idPrefix}-file`}
                  className="input"
                  type="file"
                  accept=".csv,.tsv,.txt,text/csv,text/tab-separated-values"
                  disabled={running || finished}
                  onChange={(event) => {
                    const file = event.target.files?.[0];
                    if (file) void readFile(file);
                  }}
                />
                {fileName && <span className="hint">Opened {fileName}</span>}
              </Field>
            )}
            {source === "one" && (
              <div className="single-form">
                {declared.map((input) => (
                  <Field
                    key={input.name}
                    label={sentenceCase(humanizeInput(input.name))}
                    htmlFor={`${idPrefix}-one-${input.name}`}
                  >
                    <input
                      id={`${idPrefix}-one-${input.name}`}
                      className="input"
                      disabled={running || finished}
                      value={single[input.name] ?? ""}
                      placeholder={input.example ?? ""}
                      onChange={(event) =>
                        setSingle({ ...single, [input.name]: event.target.value })
                      }
                    />
                  </Field>
                ))}
              </div>
            )}
          </>
        )}

        {parsed.error && (
          <Callout tone="info" title="OpenAdapt can't read this list yet">
            {parsed.error}
          </Callout>
        )}

        {parsed.items.length > 0 && (
          <ItemTable items={parsed.items} inputs={declared} states={states} />
        )}
        {/* How the list reads applies before it runs; once it starts, each
            row's status and the summary below say what happened. */}
        {parsed.items.length > 0 && states.length === 0 && (
          <p className="simple-sub">
            {plural(parsed.items.length, "item")}.{" "}
            {ready.length === parsed.items.length
              ? "All ready."
              : `${ready.length} ready. ${plural(parsed.items.length - ready.length, "item")} with a problem won't run.`}
            {parsed.ignored.length > 0 &&
              ` Ignored column${parsed.ignored.length === 1 ? "" : "s"}: ${parsed.ignored.join(", ")}.`}
          </p>
        )}
      </section>

      <section className="run-panel" aria-labelledby={`${idPrefix}-where`}>
        <div className="run-panel-head">
          <h2 id={`${idPrefix}-where`}>Where it runs</h2>
          <span className="simple-sub">{targetSummary(target)}</span>
        </div>
        <details className="technical">
          <summary>Change where it runs</summary>
          <div className="technical-body">
            {target && (
              <ExecutionTargetForm
                target={target}
                onChange={setTarget}
                idPrefix={`${idPrefix}-target`}
                disabled={running}
              />
            )}
            <Field
              label="Deployment settings file (for IT)"
              hint="Optional. A local YAML or JSON file with record-check and policy settings."
              htmlFor={`${idPrefix}-config`}
            >
              <input
                id={`${idPrefix}-config`}
                className="input mono"
                value={deploymentConfig}
                disabled={running}
                spellCheck={false}
                placeholder="/path/to/deployment.yaml"
                onChange={(event) => setDeploymentConfig(event.target.value)}
              />
            </Field>
          </div>
        </details>
      </section>

      <div className="run-bar">
        {running ? (
          <>
            <Status tone="run" icon="dot">
              {`Running: ${attempted} of ${ready.length} done`}
              {needYou > 0 ? `, ${needYou} need you` : ""}
            </Status>
            <Button onClick={() => (stopRequested.current = true)}>
              Stop after this item
            </Button>
          </>
        ) : finished ? (
          <Button onClick={startNewList}>Start a new list</Button>
        ) : (
          <Button variant="primary" disabled={!canRun} onClick={() => void runAll()}>
            {fromRequest
              ? openProposal?.authority === "read_only"
                ? "Run workflow (saves nothing)"
                : onlyProblems
                  ? "Run workflow"
                  : "Run workflow (requires save approval)"
              : ready.length > 0
                ? `Run ${plural(ready.length, "item")}`
                : "Run"}
          </Button>
        )}
      </div>

      {finished && !running && (
        <section className="run-summary" aria-live="polite">
          <h2>
            {stoppedAt !== null
              ? `Stopped at item ${stoppedAt + 1}`
              : needYou === 0 && notRun === 0
                ? "All done and checked"
                : "Finished this list"}
          </h2>
          <p>
            {plural(done, "item")} done and checked.
            {needYou > 0 && ` ${plural(needYou, "item")} need${needYou === 1 ? "s" : ""} you.`}
            {notRun > 0 && ` ${plural(notRun, "item")} didn't run.`}
          </p>
          {batchNote && (
            <p className="run-summary-note">
              <Icon name="search" />
              <span>{batchNote}</span>
            </p>
          )}
          <div className="row">
            {needYou > 0 && (
              <Button variant="primary" onClick={onNeedsYou}>
                Open Needs you
              </Button>
            )}
            <Button onClick={onResults}>See results</Button>
          </div>
        </section>
      )}
    </div>
  );
}

function ItemTable({
  items,
  inputs,
  states,
}: {
  items: ParsedItem[];
  inputs: QualificationParameter[];
  states: ItemState[];
}) {
  const shown = items.slice(0, 50);
  return (
    <div className="table-scroll">
      <table className="items-table">
        <thead>
          <tr>
            <th className="num">#</th>
            {inputs.map((input) => (
              <th key={input.name}>{sentenceCase(humanizeInput(input.name))}</th>
            ))}
            <th>Status</th>
          </tr>
        </thead>
        <tbody>
          {shown.map((item) => {
            const state = states[item.position];
            return (
              <tr key={item.position}>
                <td className="num tnum">{item.position + 1}</td>
                {inputs.map((input) => (
                  <td key={input.name} className="mono">
                    {item.values[input.name] ?? ""}
                  </td>
                ))}
                <td>
                  <ItemStatus item={item} state={state} />
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {items.length > shown.length && (
        <p className="fine-print">
          Showing the first {shown.length} of {items.length}. All of them run.
        </p>
      )}
    </div>
  );
}

function ItemStatus({ item, state }: { item: ParsedItem; state?: ItemState }) {
  if (!state) {
    return item.problems.length ? (
      <Status tone="warn" icon="attention">
        {item.problems.join(", ")}
      </Status>
    ) : (
      <Status tone="neutral" icon="ring">
        Ready
      </Status>
    );
  }
  switch (state.state) {
    case "waiting":
      return (
        <Status tone="neutral" icon="ring">
          Waiting
        </Status>
      );
    case "running":
      return (
        <Status tone="run" icon="dot">
          Running
        </Status>
      );
    case "not_run":
      return (
        <Status tone="neutral" icon="minus">
          Not run
        </Status>
      );
    case "skipped":
      return (
        <Status tone="neutral" icon="minus">
          {`Skipped: ${state.reason}`}
        </Status>
      );
    case "refused":
      return (
        <Status tone="neutral" icon="minus">
          {`Didn't start: ${state.reason}`}
        </Status>
      );
    case "finished": {
      const copy = resultCopy({ key: state.key, nothingWritten: state.nothingWritten });
      return (
        <Status tone={copy.tone} icon={iconForTone(copy.tone)}>
          {copy.label}
        </Status>
      );
    }
  }
}
