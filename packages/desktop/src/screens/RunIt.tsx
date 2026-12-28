// Run it: give a checked task a list of items and watch it work through them.
//
// Items run one at a time through the local engine's run_item command, which
// passes each item's values to Flow in a private file and records the result.
// The batch stops when an item's save may have gone through, because nothing
// may run blindly after an uncertain save. Items that stopped before saving go
// to Needs you and the batch moves on.
//
// With "Only ask a person about problems" on for this computer, any item that
// needs a person stops the list there, so nothing after a problem runs until a
// person has seen it. Continuing a paused list needs the engine to hold the
// list (not built yet), so the rest of the items run as a new list.
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { useT } from "../i18n/context";
import { onlyProblemsComeToYou } from "../lib/approvalMode";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { humanizeInput, plainResult, resultCopy, sentenceCase } from "../lib/outcomes";
import { parseItems, type ParsedItem } from "../lib/parseItems";
import type {
  ApprovalModeState,
  ExecutionTarget,
  QualificationParameter,
  RunItemResponse,
  TaskInputs,
  Workflow,
} from "../lib/types";
import { ExecutionTargetForm, TARGETS } from "../ui/ExecutionTargetForm";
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

function targetSummary(target: ExecutionTarget | null, notSetLabel: string): string {
  if (!target) return notSetLabel;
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
}: {
  workflowId: string;
  onCheck: (workflowId: string) => void;
  onNeedsYou: () => void;
  onResults: () => void;
  onRunningChange?: (running: boolean) => void;
}) {
  const { t, tp } = useT();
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
  const [states, setStates] = useState<ItemState[]>([]);
  const [running, setRunning] = useState(false);
  const [finished, setFinished] = useState(false);
  const [batchNote, setBatchNote] = useState("");
  const [mode, setMode] = useState<ApprovalModeState | null>(null);
  const [stoppedAt, setStoppedAt] = useState<number | null>(null);
  const stopRequested = useRef(false);
  const onlyProblems = onlyProblemsComeToYou(mode);

  useEffect(() => {
    void (async () => {
      const [list, details, approval] = await Promise.all([
        engineTry<Workflow[]>(CMD.GET_WORKFLOWS, {}, []),
        engineTry<TaskInputs>(
          CMD.GET_TASK_INPUTS,
          { workflow_id: workflowId },
          { ok: false, workflow_id: workflowId, error: t("run_it.engine_not_answering") },
        ),
        engineTry<ApprovalModeState | null>(
          CMD.GET_APPROVAL_MODE,
          { workflow_id: workflowId },
          null,
        ),
      ]);
      setMode(approval && approval.ok ? approval : null);
      setWorkflow((Array.isArray(list) ? list : []).find((item) => item.id === workflowId) ?? null);
      if (!details.ok) {
        setLoadError(details.error || t("run_it.read_inputs_error"));
        setInputs([]);
        return;
      }
      const same = details.fixed_values ?? {};
      setFixed(same);
      setInputs((details.inputs ?? []).filter((item) => !item.secret && !(item.name in same)));
      setTarget(details.target ?? { backend: "web" });
    })();
  }, [workflowId]);

  useEffect(() => {
    onRunningChange?.(running);
  }, [running, onRunningChange]);

  const declared = inputs ?? [];
  const parsed = useMemo(() => {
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
  }, [source, pasted, single, declared]);

  const ready = parsed.items.filter((item) => item.problems.length === 0);
  const blocked = Boolean(workflow?.blocked);
  const notReady = workflow !== null && workflow.readiness !== "ready";
  const canRun =
    !running &&
    !finished &&
    ready.length > 0 &&
    !blocked &&
    !notReady &&
    target !== null &&
    !parsed.error;

  async function readFile(file: File) {
    setFileName(file.name);
    const text = await file.text();
    setPasted(text);
  }

  async function runAll() {
    if (!canRun || !target) return;
    stopRequested.current = false;
    setRunning(true);
    setFinished(false);
    setBatchNote("");
    setStoppedAt(null);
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
          setBatchNote(t("run_it.batch_stopped_user"));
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
            t("run_it.batch_lost_track", { n: item.position + 1, error: String(error) }),
          );
          break;
        }
        if (response.pre_action_refusal || !response.item) {
          next[item.position] = {
            state: "refused",
            reason: response.error || t("run_it.batch_did_not_start"),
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
          setBatchNote(t("run_it.batch_approval_timeout", { n: item.position + 1 }));
          break;
        }
        if (onlyProblems && needsPerson) {
          // With the switch on, any item that needs a person stops the list.
          const label = response.item.label ? ` (${response.item.label})` : "";
          setStoppedAt(item.position);
          setBatchNote(t("run_it.batch_needs_you", { n: item.position + 1, label }));
          break;
        }
        if (plain.key !== "done_checked" && !plain.nothingWritten) {
          setBatchNote(t("run_it.batch_uncertain_save", { n: item.position + 1 }));
          break;
        }
      }
    } finally {
      setStates(
        next.map((state): ItemState =>
          state.state === "waiting" || state.state === "running" ? { state: "not_run" } : state,
        ),
      );
      setRunning(false);
      setFinished(true);
    }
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
    { value: "paste" as const, label: t("run_it.source_paste") },
    { value: "file" as const, label: t("run_it.source_file") },
    { value: "one" as const, label: t("run_it.source_one") },
  ];

  return (
    <div className="content simple">
      <PageHead
        title={workflow ? t("run_it.title_named", { name: workflow.name }) : t("run_it.title_default")}
        sub={
          onlyProblems
            ? t("run_it.sub_only_problems")
            : t("run_it.sub_default")
        }
      />

      {loadError && (
        <Callout tone="warn" title={t("run_it.load_error_title")}>
          {loadError}
        </Callout>
      )}
      {notReady && (
        <Callout tone="info" title={t("run_it.check_first_title")}>
          {t("run_it.check_first_body")}
          <div className="callout-actions">
            <Button size="sm" variant="primary" onClick={() => onCheck(workflowId)}>
              {t("run_it.check_it")}
            </Button>
          </div>
        </Callout>
      )}
      {blocked && (
        <Callout tone="warn" title={t("run_it.blocked_title")}>
          {t("run_it.blocked_body")}
          <div className="callout-actions">
            <Button size="sm" onClick={onNeedsYou}>
              {t("run_it.open_needs_you")}
            </Button>
          </div>
        </Callout>
      )}

      <section className="run-panel" aria-labelledby={`${idPrefix}-items`}>
        <div className="run-panel-head">
          <h2 id={`${idPrefix}-items`}>{t("run_it.items_heading")}</h2>
          <SegControl options={sources} value={source} onChange={setSource} />
        </div>
        {Object.keys(fixed).length > 0 && (
          <p className="input-chips">
            <span>{t("run_it.same_on_every")}</span>
            {Object.entries(fixed).map(([name, value]) => (
              <span className="chip-plain" key={name}>
                {sentenceCase(humanizeInput(name))}: {value}
              </span>
            ))}
          </p>
        )}
        {declared.length > 0 && (
          <p className="input-chips">
            <span>{t("run_it.each_needs")}</span>
            {declared.map((input) => (
              <span className="chip-plain" key={input.name}>
                {sentenceCase(humanizeInput(input.name))}
                {!input.required && <em>{t("run_it.optional")}</em>}
              </span>
            ))}
          </p>
        )}

        {source === "paste" && (
          <Field
            label={t("run_it.paste_label")}
            hint={t("run_it.paste_hint")}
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
            label={t("run_it.file_label")}
            hint={t("run_it.file_hint")}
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
            {fileName && <span className="hint">{t("run_it.opened_file", { name: fileName })}</span>}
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

        {parsed.error && (
          <Callout tone="info" title={t("run_it.cant_read_title")}>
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
              ? t("run_it.all_ready")
              : tp("run_it.some_ready", parsed.items.length - ready.length, {
                  ready: ready.length,
                })}
            {parsed.ignored.length > 0 &&
              tp("run_it.ignored_cols", parsed.ignored.length, {
                cols: parsed.ignored.join(", "),
              })}
          </p>
        )}
      </section>

      <section className="run-panel" aria-labelledby={`${idPrefix}-where`}>
        <div className="run-panel-head">
          <h2 id={`${idPrefix}-where`}>{t("run_it.where_heading")}</h2>
          <span className="simple-sub">{targetSummary(target, t("run_it.target_not_set"))}</span>
        </div>
        <details className="technical">
          <summary>{t("run_it.change_where")}</summary>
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
              label={t("run_it.deployment_label")}
              hint={t("run_it.deployment_hint")}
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
              {t("run_it.running_status", { attempted, total: ready.length })}
              {needYou > 0 ? t("run_it.running_need_you", { count: needYou }) : ""}
            </Status>
            <Button onClick={() => (stopRequested.current = true)}>
              {t("run_it.stop_after")}
            </Button>
          </>
        ) : finished ? (
          <Button onClick={startNewList}>{t("run_it.start_new_list")}</Button>
        ) : (
          <Button variant="primary" disabled={!canRun} onClick={() => void runAll()}>
            {ready.length > 0 ? tp("run_it.run_items", ready.length) : t("run_it.run_button")}
          </Button>
        )}
      </div>

      {finished && !running && (
        <section className="run-summary" aria-live="polite">
          <h2>
            {stoppedAt !== null
              ? t("run_it.stopped_at", { n: stoppedAt + 1 })
              : needYou === 0 && notRun === 0
                ? t("run_it.all_done")
                : t("run_it.finished_list")}
          </h2>
          <p>
            {tp("run_it.summary_done", done)}
            {needYou > 0 && tp("run_it.summary_need_you", needYou)}
            {notRun > 0 && tp("run_it.summary_not_run", notRun)}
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
                {t("run_it.open_needs_you")}
              </Button>
            )}
            <Button onClick={onResults}>{t("run_it.see_results")}</Button>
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
  const { t } = useT();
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
            <th>{t("common.status")}</th>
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
          {t("run_it.showing_first", { shown: shown.length, total: items.length })}
        </p>
      )}
    </div>
  );
}

function ItemStatus({ item, state }: { item: ParsedItem; state?: ItemState }) {
  const { t } = useT();
  if (!state) {
    return item.problems.length ? (
      <Status tone="warn" icon="attention">
        {item.problems.join(", ")}
      </Status>
    ) : (
      <Status tone="neutral" icon="ring">
        {t("run_it.status.ready")}
      </Status>
    );
  }
  switch (state.state) {
    case "waiting":
      return (
        <Status tone="neutral" icon="ring">
          {t("run_it.status.waiting")}
        </Status>
      );
    case "running":
      return (
        <Status tone="run" icon="dot">
          {t("run_it.status.running")}
        </Status>
      );
    case "not_run":
      return (
        <Status tone="neutral" icon="minus">
          {t("run_it.status.not_run")}
        </Status>
      );
    case "skipped":
      return (
        <Status tone="neutral" icon="minus">
          {t("run_it.status.skipped", { reason: state.reason })}
        </Status>
      );
    case "refused":
      return (
        <Status tone="neutral" icon="minus">
          {t("run_it.status.refused", { reason: state.reason })}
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
