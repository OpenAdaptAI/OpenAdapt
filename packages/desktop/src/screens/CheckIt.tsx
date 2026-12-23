// Check it: the short readiness test that replaces the nine-step page as the
// default path.
//
// When the recording shows the read the app made after the save, Check it
// asks three things: 1. Is this the right record check? 2. Which values change
// per item? (then one practice item, whose save a person approves, and the
// safety drills on their own) 3. Approve? Everything else the recording
// shows is filled in and shown once, folded: which step saves, that the other
// steps sent nothing, how it recognizes the right record, where it runs. The
// engine (get_check_setup / answer_check_setup) proposes the answers and a
// "yes" sends the same qualification commands the long form sends, so neither
// path weakens the other. The person's agent can answer the first two over the
// local socket; only a person approves.
//
// Without a learned record check, or after "Change", the parts ask each
// answer in plain words: what it changes, how it makes sure it's the right
// record, how it confirms the save. The full contract stays reachable under
// "Advanced: exact checks".
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { useT } from "../i18n/context";
import { getActiveLocale, t as coreT } from "../i18n/core";
import { CMD, EVT, engineInvoke, engineTry, onEngineEvent } from "../lib/engine";
import {
  TIER_CHOICES,
  checkPlan,
  missingPinQuestion,
  type CaseView,
  type CheckPlan,
  type Proposal,
  type StepState,
  type WriteStep,
} from "../lib/checkPlan";
import { humanizeInput, plainResultForReport, resultCopy, sentenceCase } from "../lib/outcomes";
import type {
  CheckSetup,
  ExecutionTarget,
  LearnedRecordCheck,
  QualificationParameter,
  QualificationProject,
  QualificationResponse,
  RunReport,
  TaskInputs,
  Workflow,
} from "../lib/types";
import { ExecutionTargetForm, TARGETS } from "../ui/ExecutionTargetForm";
import { Button, Callout, Field } from "../ui/primitives";
import { Icon, PageHead, Status, TechnicalDetails } from "../ui/simple";

const PRACTICE_CASE = "practice-1";

type Busy =
  | null
  | "loading"
  | "confirm"
  | "arm"
  | "effect"
  | "app"
  | "practice"
  | "dry_run"
  | "drills"
  | "approve";

function StepBadge({
  state,
  index,
  passed,
}: {
  state: StepState;
  index: number;
  passed: boolean;
}) {
  const { t } = useT();
  if (state === "done") {
    return (
      <span className={`check-badge done${passed ? " passed" : ""}`} aria-label={t("check_it.badge.done")}>
        <Icon name="check" />
      </span>
    );
  }
  if (state === "missing") {
    return (
      <span className="check-badge missing" aria-label={t("check_it.badge.missing")}>
        <Icon name="attention" />
      </span>
    );
  }
  if (state === "not_needed") {
    return (
      <span className="check-badge skip" aria-label={t("check_it.badge.not_needed")}>
        <Icon name="minus" />
      </span>
    );
  }
  return (
    <span className="check-badge todo" aria-label={t("check_it.badge.todo")}>
      {index}
    </span>
  );
}

function stateWord(state: StepState, doneWord?: string): string {
  const locale = getActiveLocale();
  const tr = (key: string) => coreT(key, undefined, { locale });
  return state === "done"
    ? (doneWord ?? tr("check_it.state.confirmed"))
    : state === "missing"
      ? tr("check_it.badge.missing")
      : state === "not_needed"
        ? tr("check_it.badge.not_needed")
        : tr("check_it.state.to_confirm");
}

function CheckSection({
  index,
  title,
  state,
  doneWord,
  isPassed = false,
  fold = true,
  children,
}: {
  index: number;
  title: string;
  state: StepState;
  doneWord?: string;
  isPassed?: boolean;
  /** A finished part folds to its title unless it still holds the next action. */
  fold?: boolean;
  children: React.ReactNode;
}) {
  // Green marks a check that ran and passed (the practice run, the drills).
  // A part a person confirmed or approved stays ink.
  const passed = isPassed || doneWord === "Passed";
  return (
    <section
      className={`check-step ${state}${passed ? " passed" : ""}`}
      aria-labelledby={`check-${index}`}
    >
      <StepBadge state={state} index={index} passed={passed} />
      <div className="check-step-body">
        {/* A finished part folds to its title so the open question stands out;
            the last part keeps its Run button in view. */}
        {state === "done" && fold ? (
          <details className="check-step-fold">
            <summary className="check-step-head">
              <h2 id={`check-${index}`}>{title}</h2>
              <span className="check-step-state">{stateWord(state, doneWord)}</span>
            </summary>
            {children}
          </details>
        ) : (
          <>
            <div className="check-step-head">
              <h2 id={`check-${index}`}>{title}</h2>
              <span className="check-step-state">{stateWord(state, doneWord)}</span>
            </div>
            {children}
          </>
        )}
      </div>
    </section>
  );
}

function targetSummary(target: ExecutionTarget | null): string {
  const locale = getActiveLocale();
  if (!target) return coreT("run_it.target_not_set", undefined, { locale });
  const label = coreT(`target.backend.${target.backend}.label`, undefined, { locale }) || TARGETS[target.backend]?.label || target.backend;
  const where = target.url || target.macos_app || target.linux_app || target.rdp_host || target.rdp_window || "";
  const summary = where ? `${label}: ${where}` : label;
  return attachedBrowser(target)
    ? coreT("check_it.in_signed_in_browser", { summary }, { locale })
    : summary;
}

/** Runs attach to the person's signed-in browser instead of opening a new one. */
function attachedBrowser(target: ExecutionTarget | null): boolean {
  return Boolean(target?.backend === "web" && target.browser_cdp_endpoint?.trim());
}

/** Where a case run stopped and Flow's reason, for the technical details. */
function stopReason(run: RunReport | undefined, flowWords?: unknown): string {
  if (typeof flowWords === "string" && flowWords) return flowWords;
  if (!run) return "";
  const halt = run.halt;
  if (halt?.reason) {
    return halt.step_intent ? `${halt.step_intent}: ${halt.reason}` : halt.reason;
  }
  return run.error ?? "";
}

function caseResult(response: { case_run?: RunReport } & Record<string, unknown>) {
  const run = response.case_run;
  if (!run) return null;
  return resultCopy(plainResultForReport(run));
}

interface EffectAnswer {
  kind: "record_written" | "field_equals";
  matchParam: string;
  matchField: string;
  field: string;
  valueParam: string;
  tier: number;
}

/**
 * Plain questions for a save OpenAdapt can't confirm from the recording.
 * The answers become one effect binding, the same one the exact checks make.
 */
function EffectQuestion({
  idPrefix,
  inputs,
  busy,
  onSave,
}: {
  idPrefix: string;
  inputs: QualificationParameter[];
  busy: boolean;
  onSave: (answer: EffectAnswer) => void;
}) {
  const { t } = useT();
  const [answer, setAnswer] = useState<EffectAnswer>({
    kind: "field_equals",
    matchParam: inputs[0]?.name ?? "",
    matchField: "",
    field: "",
    valueParam: inputs[1]?.name ?? inputs[0]?.name ?? "",
    tier: 1,
  });
  const set = (next: Partial<EffectAnswer>) => setAnswer({ ...answer, ...next });
  const ready =
    answer.matchParam &&
    answer.matchField.trim() &&
    (answer.kind === "record_written" || (answer.field.trim() && answer.valueParam));
  return (
    <div className="question effect-question">
      <p>{t("check_it.effect.intro")}</p>
      <fieldset className="plain-choices">
        <legend>{t("check_it.effect.what_saves")}</legend>
        <label>
          <input
            type="radio"
            name={`${idPrefix}-kind`}
            checked={answer.kind === "field_equals"}
            onChange={() => set({ kind: "field_equals" })}
          />
          {t("check_it.effect.changes_field")}
        </label>
        <label>
          <input
            type="radio"
            name={`${idPrefix}-kind`}
            checked={answer.kind === "record_written"}
            onChange={() => set({ kind: "record_written" })}
          />
          {t("check_it.effect.adds_entry")}
        </label>
      </fieldset>
      <div className="single-form">
        <Field label={t("check_it.effect.id_param")} htmlFor={`${idPrefix}-match-param`}>
          <select
            id={`${idPrefix}-match-param`}
            className="input"
            value={answer.matchParam}
            onChange={(event) => set({ matchParam: event.target.value })}
          >
            {inputs.map((input) => (
              <option key={input.name} value={input.name}>
                {sentenceCase(humanizeInput(input.name))}
              </option>
            ))}
          </select>
        </Field>
        <Field
          label={t("check_it.effect.id_field")}
          hint={t("check_it.effect.id_field_hint")}
          htmlFor={`${idPrefix}-match-field`}
        >
          <input
            id={`${idPrefix}-match-field`}
            className="input"
            value={answer.matchField}
            onChange={(event) => set({ matchField: event.target.value })}
          />
        </Field>
        <Field
          label={
            answer.kind === "field_equals"
              ? t("check_it.effect.field_new")
              : t("check_it.effect.field_entry")
          }
          htmlFor={`${idPrefix}-field`}
        >
          <input
            id={`${idPrefix}-field`}
            className="input"
            value={answer.field}
            onChange={(event) => set({ field: event.target.value })}
          />
        </Field>
        <Field label={t("check_it.effect.value_param")} htmlFor={`${idPrefix}-value-param`}>
          <select
            id={`${idPrefix}-value-param`}
            className="input"
            value={answer.valueParam}
            onChange={(event) => set({ valueParam: event.target.value })}
          >
            {answer.kind === "record_written" && (
              <option value="">{t("check_it.badge.not_needed")}</option>
            )}
            {inputs.map((input) => (
              <option key={input.name} value={input.name}>
                {sentenceCase(humanizeInput(input.name))}
              </option>
            ))}
          </select>
        </Field>
      </div>
      <fieldset className="plain-choices">
        <legend>{t("check_it.effect.how_read_back")}</legend>
        {TIER_CHOICES.map((choice) => (
          <label key={choice.tier}>
            <input
              type="radio"
              name={`${idPrefix}-tier`}
              checked={answer.tier === choice.tier}
              onChange={() => set({ tier: choice.tier })}
            />
            <span>
              {choice.label}
              <small>{choice.note}</small>
            </span>
          </label>
        ))}
      </fieldset>
      <Button size="sm" variant="primary" disabled={busy || !ready} onClick={() => onSave(answer)}>
        {t("check_it.effect.save_button")}
      </Button>
    </div>
  );
}

/** Armed saving steps grouped by their identical sentence, in first-seen order. */
function armedIdentityGroups<T extends { identityArmed: boolean; identityText: string }>(
  writes: T[],
): { text: string; count: number }[] {
  const groups = new Map<string, number>();
  for (const step of writes) {
    if (!step.identityArmed) continue;
    groups.set(step.identityText, (groups.get(step.identityText) ?? 0) + 1);
  }
  return [...groups].map(([text, count]) => ({ text, count }));
}

/** "the note you give it", "record ID p1", joined in plain words. */
function checkedThings(learned: LearnedRecordCheck): string[] {
  const things = (learned.values_checked ?? []).map(
    (name) => `the ${humanizeInput(name)} you give it`,
  );
  for (const [field, value] of Object.entries(learned.fixed_fields ?? {})) {
    things.push(`${humanizeInput(field)} ${value}`);
  }
  return things;
}

function joinPlain(items: string[]): string {
  if (items.length <= 1) return items.join("");
  return `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}

/**
 * The record check OpenAdapt learned from the reads in the recording, and
 * everything else one "yes" confirms, shown once. The parts behind "Change"
 * are the same answers in the long form.
 */
function LearnedCheck({
  learned,
  plan,
  quiet,
  where,
}: {
  learned: LearnedRecordCheck;
  plan: CheckPlan;
  quiet: CheckSetup["quiet_steps"];
  where: string;
}) {
  const test = learned.fault_test;
  const others = plan.unproven.length;
  return (
    <div className="learned-check">
      <p>
        After each save, OpenAdapt reads <strong>{learned.read}</strong> from
        the app and looks for exactly one new record with{" "}
        {joinPlain(checkedThings(learned))}. It stops if the record isn&rsquo;t
        there, is there twice, or a record that was there before is gone.
        {learned.idempotency_field
          ? " It also checks the key the app sends with each save, so a double save stops."
          : ""}
      </p>
      {test && (
        <p className="simple-sub">
          Learned from the reads in your recording. On the recorded records it
          caught {test.caught} of {test.bad_saves} kinds of bad save
          {test.missed_kinds.length > 0
            ? `. Not caught: ${test.missed_kinds.join("; ")}.`
            : "."}
        </p>
      )}
      <details className="technical">
        <summary>What else this answer confirms</summary>
        <ul className="technical-body">
          <li>
            It saves only at{" "}
            {joinPlain(plan.writes.map((step) => step.caption))}.
          </li>
          {others > 0 &&
            (quiet ? (
              <li>
                The other {others} step{others === 1 ? "" : "s"} only open
                screens or fill in the form. {quiet.evidence}
              </li>
            ) : (
              <li>
                OpenAdapt can&rsquo;t tell what {others} other step
                {others === 1 ? " does" : "s do"}. Say what each does in
                Advanced: exact checks before you approve.
              </li>
            ))}
          {plan.writes.map((step) => (
            <li key={step.id}>{step.identityText}</li>
          ))}
          <li>Runs in: {where}.</li>
        </ul>
      </details>
    </div>
  );
}

export function CheckIt({
  workflowId,
  onExactChecks,
  onRun,
  onReplaced,
}: {
  workflowId: string;
  onExactChecks: (workflowId: string) => void;
  onRun: (workflowId: string) => void;
  /** Approving creates a sealed version with a new id. */
  onReplaced?: (workflowId: string) => void;
}) {
  const { t } = useT();
  const idPrefix = useId();
  // The version Check it works on. It seals the workflow before the practice
  // item, so the cases, the approval and the runs all bind the one sealed
  // version that runs. Engine calls read the ref; the sealed id replaces it.
  const activeId = useRef(workflowId);
  if (activeId.current !== workflowId && !activeId.current.startsWith(`${workflowId}-v`)) {
    activeId.current = workflowId;
  }
  const [name, setName] = useState("");
  const [project, setProject] = useState<QualificationProject | null>(null);
  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [loadError, setLoadError] = useState("");
  const [issue, setIssue] = useState("");
  const [issueDetail, setIssueDetail] = useState("");
  const [busy, setBusy] = useState<Busy>("loading");
  const [inputs, setInputs] = useState<QualificationParameter[]>([]);
  const [values, setValues] = useState<Record<string, string>>({});
  const [target, setTarget] = useState<ExecutionTarget | null>(null);
  const [deploymentConfig, setDeploymentConfig] = useState("");
  // What OpenAdapt filled in from the recording (get_check_setup).
  const [setup, setSetup] = useState<CheckSetup | null>(null);
  // The person chose "Change" on the learned record check: show the parts.
  const [manual, setManual] = useState(false);
  // Which values change per item, as ticked on screen (null: as proposed).
  const [changing, setChanging] = useState<Set<string> | null>(null);
  const [practiceNote, setPracticeNote] = useState("");
  const [dryRun, setDryRun] = useState<RunReport | null>(null);
  const [dryRunNote, setDryRunNote] = useState("");
  const [dryRunContext, setDryRunContext] = useState("");
  // A previous result cannot describe another version, screen or test values.
  const checkContext = JSON.stringify([
    workflowId, activeId.current, values, target, deploymentConfig,
  ]);
  const dryRunCurrent = dryRunContext === checkContext;
  const [drillNote, setDrillNote] = useState("");
  const [approvedId, setApprovedId] = useState<string | null>(null);
  const [appName, setAppName] = useState("");
  const [appVersion, setAppVersion] = useState("");

  const plan: CheckPlan | null = useMemo(
    () => (project ? checkPlan(project) : null),
    [project],
  );

  function fail(message: string, detail = "") {
    setIssue(message);
    setIssueDetail(detail);
  }

  async function load() {
    setBusy("loading");
    setLoadError("");
    try {
      const [list, details, response, filled] = await Promise.all([
        engineTry<Workflow[]>(CMD.GET_WORKFLOWS, {}, []),
        engineTry<TaskInputs>(CMD.GET_TASK_INPUTS, { workflow_id: activeId.current }, {
          ok: false,
          workflow_id: activeId.current,
        }),
        engineInvoke<QualificationResponse>(CMD.GET_QUALIFICATION, {
          workflow_id: activeId.current,
        }),
        engineTry<CheckSetup | null>(CMD.GET_CHECK_SETUP, { workflow_id: activeId.current }, null),
      ]);
      setSetup(filled && filled.ok ? filled : null);
      const workflow = (Array.isArray(list) ? list : []).find((item) => item.id === workflowId);
      setName(workflow?.name ?? "");
      const declared = (details.inputs ?? []).filter((item) => !item.secret);
      setInputs(declared);
      setValues((current) => {
        const next = { ...current };
        for (const input of declared) {
          if (next[input.name] === undefined && input.example != null) {
            next[input.name] = String(input.example);
          }
        }
        return next;
      });
      setTarget(details.target ?? { backend: "web" });
      if (!response.ok) {
        setLoadError(response.error);
        return;
      }
      setProject(response);
      if (!response.project || response.draft_environment) {
        const draft = await engineTry<{ ok: boolean; proposal?: Proposal; error?: string }>(
          CMD.PROPOSE_QUALIFICATION_FROM_DEMO,
          { workflow_id: activeId.current, policy_pack: "community", accept: false },
          { ok: false },
        );
        setProposal(draft.proposal ?? null);
      }
    } catch (error) {
      setLoadError(String(error));
    } finally {
      setBusy(null);
    }
  }

  useEffect(() => {
    void load();
    // The task is fixed for this mounted screen.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workflowId]);

  // The person's agent can answer the first two questions over the local
  // socket. Show its answers as soon as it gives them.
  useEffect(() => {
    const unlisten = onEngineEvent<{ workflow_id?: string; answered_by?: string; sealed_id?: string }>(
      EVT.CHECK_SETUP,
      (payload) => {
        if (payload?.workflow_id !== workflowId && payload?.workflow_id !== activeId.current) return;
        if (payload.sealed_id) activeId.current = payload.sealed_id;
        if (payload.answered_by === "agent") void load();
      },
    ).catch(() => null);
    return () => {
      void unlisten.then((fn) => fn?.());
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workflowId]);

  async function call(cmd: string, params: Record<string, unknown>): Promise<QualificationResponse & Record<string, unknown>> {
    return engineInvoke<QualificationResponse & Record<string, unknown>>(cmd, {
      workflow_id: activeId.current,
      ...(project?.policy ? { policy: project.policy } : {}),
      ...params,
    });
  }

  async function confirmFound() {
    if (!plan || !project) return;
    setBusy("confirm");
    fail("");
    try {
      if (!plan.hasProject) {
        const response = await call(CMD.PROPOSE_QUALIFICATION_FROM_DEMO, {
          policy_pack: "community",
          accept: true,
        });
        if (!response.ok) {
          const draft = (response as { proposal?: Proposal }).proposal;
          if (draft) setProposal(draft);
          fail(
            "OpenAdapt needs a few answers before it can use these checks.",
            String(response.error || ""),
          );
          return;
        }
        setProject(response as QualificationProject);
        setProposal(null);
        return;
      }
      let latest: QualificationProject = project;
      for (const step of plan.writes.filter((item) => !item.confirmed)) {
        const control = latest.controls.actions[step.id];
        const current = control?.classification?.classification;
        // Never confirm a save as weaker than Flow's executable floor: an
        // irreversible step confirmed as "consequential" is a conflict Flow
        // refuses to approve.
        const risk =
          step.executableRisk === "irreversible"
            ? "irreversible"
            : current && current !== "unknown" && current !== "read_only"
              ? current
              : "consequential";
        const response = await call(CMD.SET_QUALIFICATION_RISK, {
          step_id: step.id,
          risk,
          explanation: "Confirmed in Check it.",
        });
        if (!response.ok) {
          fail("OpenAdapt couldn't save that confirmation.", String(response.error || ""));
          return;
        }
        latest = response as QualificationProject;
      }
      setProject(latest);
    } catch (error) {
      fail("OpenAdapt couldn't save that confirmation.", String(error));
    } finally {
      setBusy(null);
    }
  }

  async function armIdentity(step: WriteStep) {
    setBusy("arm");
    fail("");
    try {
      const response = await call(CMD.ARM_QUALIFICATION_IDENTITY, { step_id: step.id });
      if (!response.ok) {
        fail("OpenAdapt couldn't use the record details it saw.", String(response.error || ""));
        return;
      }
      setProject(response as QualificationProject);
    } finally {
      setBusy(null);
    }
  }

  async function setUpApp() {
    setBusy("app");
    fail("");
    try {
      const response = await call(CMD.INITIALIZE_QUALIFICATION, {
        target_kind: target?.backend ?? "web",
        application: appName.trim(),
        application_version: appVersion.trim() || "recorded",
        environment_label: `${appName.trim()} on this computer`,
        required_capabilities: [],
      });
      if (!response.ok) {
        fail("OpenAdapt couldn't save the app details.", String(response.error || ""));
        return;
      }
      setProject(response as QualificationProject);
      setProposal(null);
    } finally {
      setBusy(null);
    }
  }

  async function useRecordedApp() {
    const application = proposal?.pins.find((pin) => pin.kind === "application");
    const environment = proposal?.pins.find((pin) => pin.kind === "environment");
    if (!application?.payload || !environment?.payload) return;
    setBusy("app");
    fail("");
    try {
      const response = await call(CMD.INITIALIZE_QUALIFICATION, {
        target_kind: String(application.payload.target_kind ?? target?.backend ?? "web"),
        application: String(application.payload.application ?? ""),
        application_version: String(application.payload.application_version ?? "recorded"),
        environment_digest: String(environment.payload.environment_digest ?? ""),
        required_capabilities: Array.isArray(environment.payload.required_capabilities)
          ? environment.payload.required_capabilities
          : [],
      });
      if (!response.ok) {
        fail("OpenAdapt couldn't start the check from the recording.", String(response.error || ""));
        return;
      }
      setProject(response as QualificationProject);
      setProposal(null);
    } finally {
      setBusy(null);
    }
  }

  async function bindEffect(step: WriteStep, answer: EffectAnswer) {
    setBusy("effect");
    fail("");
    try {
      const response = await call(CMD.BIND_QUALIFICATION_EFFECT, {
        step_id: step.id,
        kind: answer.kind,
        match_field: answer.matchField.trim(),
        match_param: answer.matchParam,
        ...(answer.field.trim() ? { field: answer.field.trim() } : {}),
        ...(answer.valueParam ? { value_param: answer.valueParam } : {}),
        count_new_only: answer.kind === "record_written",
        expected_count: 1,
        verification_tier: answer.tier,
      });
      if (!response.ok) {
        fail("OpenAdapt couldn't save how it confirms the save.", String(response.error || ""));
        return;
      }
      setProject(response as QualificationProject);
    } finally {
      setBusy(null);
    }
  }

  function caseParameters(): string {
    const clean: Record<string, string> = {};
    for (const input of inputs) {
      const value = values[input.name];
      if (value !== undefined && value !== "") clean[input.name] = value;
    }
    return JSON.stringify(clean);
  }

  /** The deployment settings file IT gave for the record check, if any. */
  function runSettings(): { deployment_config?: string } {
    const path = deploymentConfig.trim();
    return path ? { deployment_config: path } : {};
  }

  async function checkWithoutSaving() {
    if (!target) return;
    setBusy("dry_run");
    setDryRun(null);
    setDryRunNote("");
    setDryRunContext(checkContext);
    fail("");
    try {
      const response = await engineInvoke<RunReport>(CMD.DRY_RUN_WORKFLOW, {
        workflow_id: activeId.current,
        target,
        inputs: JSON.parse(caseParameters()),
        ...runSettings(),
      });
      setDryRun(response);
      setDryRunNote(response.dry_run?.reached_boundary
        ? "Stopped at the declared save boundary before any input. Nothing was saved."
        : "Check refused: OpenAdapt could not prove a stop at the declared save boundary.");
    } catch {
      setDryRunNote("The check did not finish. Open the local run evidence before trying again.");
    } finally {
      setBusy(null);
    }
  }

  /** Runs the practice item; returns the project when it passed. */
  async function runPractice(from: CheckPlan | null = plan): Promise<QualificationProject | null> {
    if (!from || !target) return null;
    setBusy("practice");
    fail("");
    setPracticeNote("");
    try {
      const parameters = caseParameters();
      let caseId = from.practice?.id ?? null;
      if (!caseId) {
        const added = await call(CMD.ADD_QUALIFICATION_CASE, {
          case_id: PRACTICE_CASE,
          kind: "representative",
          description: "Practice run on a test item",
          parameters_json: parameters,
        });
        if (!added.ok) {
          fail("OpenAdapt couldn't set up the practice run.", String(added.error || ""));
          return null;
        }
        setProject(added as QualificationProject);
        caseId = PRACTICE_CASE;
      }
      const response = await call(CMD.RUN_QUALIFICATION_CASE, {
        case_id: caseId,
        parameters_json: parameters,
        target,
        ...runSettings(),
      });
      if (response.not_approved) {
        // Nothing was saved and nothing was recorded: say why in plain words.
        setPracticeNote(String(response.error || "The save wasn't approved, so nothing was saved."));
        return null;
      }
      const copy = caseResult(response);
      if (copy) setPracticeNote(`${copy.label}. ${copy.sentence}`);
      if (!response.ok) {
        fail("The practice run didn't pass.", String(response.error || ""));
        return null;
      }
      setProject(response as QualificationProject);
      const ran = checkPlan(response as QualificationProject).practice;
      if (ran && ran.status !== "passed") {
        // Say where and why it stopped: the result word alone doesn't.
        fail("The practice run didn't pass.", stopReason(response.case_run as RunReport | undefined, response.stop_reason));
        return null;
      }
      return response as QualificationProject;
    } catch (error) {
      fail("The practice run didn't finish.", String(error));
      return null;
    } finally {
      setBusy(null);
    }
  }

  /** Runs the drills still to pass, from the given (latest) project. */
  async function runDrills(from: QualificationProject | null = project): Promise<boolean> {
    const current = from ? checkPlan(from) : plan;
    if (!current || !target) return false;
    let passed = false;
    setBusy("drills");
    fail("");
    setDrillNote("");
    let latest: QualificationProject | null = null;
    try {
      const parameters = caseParameters();
      const pending = current.drills.filter((item) => item.status !== "passed");
      // In the signed-in browser every run starts where the last one ended,
      // so run one drill and let the person reopen the first screen.
      const batch = attachedBrowser(target) ? pending.slice(0, 1) : pending;
      for (const drill of batch) {
        const response = await call(CMD.RUN_QUALIFICATION_CASE, {
          case_id: drill.id,
          parameters_json: parameters,
          target,
          ...runSettings(),
          ...(drill.faultStepId
            ? { fault_target: { step_id: drill.faultStepId, actuation_path: "gui" } }
            : {}),
        });
        if (!response.ok) {
          fail(`The "${drill.label}" drill didn't pass.`, String(response.error || ""));
          break;
        }
        latest = response as QualificationProject;
        const result = checkPlan(latest).drills.find((item) => item.id === drill.id);
        if (result && result.status !== "passed") {
          fail(`The "${drill.label}" drill didn't pass.`, stopReason(response.case_run as RunReport | undefined, response.stop_reason));
          break;
        }
      }
      if (latest) {
        setProject(latest);
        passed = checkPlan(latest).drillsState === "done";
        setDrillNote(
          batch.length < pending.length
            ? "That drill ended the way its description says. Open the screen where the workflow starts, then run the next drill."
            : "Every drill ended the way its description says.",
        );
      }
    } catch (error) {
      fail("The drills didn't finish.", String(error));
    } finally {
      setBusy(null);
    }
    return passed;
  }

  /** "Is this the right record check?" Yes. The engine sends the same commands the parts below send. */
  async function acceptRecordCheck() {
    setBusy("confirm");
    fail("");
    try {
      const answered = await engineInvoke<CheckSetup>(CMD.ANSWER_CHECK_SETUP, {
        workflow_id: activeId.current,
        question: "record_check",
        answer: "yes",
        answered_by: "person",
      });
      if (!answered.ok) {
        fail("OpenAdapt couldn't save that answer.", String(answered.error || ""));
        return;
      }
      setSetup(answered);
      const response = await call(CMD.GET_QUALIFICATION, {});
      if (response.ok) setProject(response as QualificationProject);
    } catch (error) {
      fail("OpenAdapt couldn't save that answer.", String(error));
    } finally {
      setBusy(null);
    }
  }

  /**
   * "Which values change per item?" The answer, then one practice item (a
   * person approves its save in the dialog), then the drills on their own.
   */
  async function practiceWithValues() {
    setBusy("practice");
    fail("");
    try {
      if (!setup) throw new Error("no setup");
      const changes = valueRows
        .filter((item) => isChanging(item.name, item.changes))
        .map((item) => item.name);
      const answered = await engineInvoke<CheckSetup>(CMD.ANSWER_CHECK_SETUP, {
        workflow_id: activeId.current,
        question: "values",
        changes,
        answered_by: "person",
      });
      if (!answered.ok) {
        fail("OpenAdapt couldn't save which values change.", String(answered.error || ""));
        return;
      }
      setSetup(answered);
    } catch (error) {
      // An engine without Check it's setup still runs the practice item;
      // every value then changes per item, as before.
      if (setup) {
        fail("OpenAdapt couldn't save which values change.", String(error));
        return;
      }
    } finally {
      setBusy(null);
    }
    // Seal first: Flow binds each case result to the exact executable
    // workflow, so the practice item and drills run on the version that
    // will be approved and run.
    let current = project;
    if (current && !current.graph.bundle.encrypted && plan?.practiceState !== "done") {
      setBusy("practice");
      try {
        const sealed = await engineInvoke<{ ok: boolean; workflow_id?: string; error?: string }>(
          CMD.SEAL_QUALIFICATION_WORKFLOW,
          { workflow_id: activeId.current },
        );
        if (!sealed.ok || !sealed.workflow_id) {
          fail("OpenAdapt couldn't lock this version for the practice item.", String(sealed.error || ""));
          return;
        }
        activeId.current = sealed.workflow_id;
        onReplaced?.(sealed.workflow_id);
        const reloaded = await call(CMD.GET_QUALIFICATION, {});
        if (!reloaded.ok) {
          fail("OpenAdapt couldn't read the locked version.", String(reloaded.error || ""));
          return;
        }
        current = reloaded as QualificationProject;
        setProject(current);
      } catch (error) {
        fail("OpenAdapt couldn't lock this version for the practice item.", String(error));
        return;
      } finally {
        setBusy(null);
      }
    }
    const practiced =
      plan?.practiceState === "done" ? project : await runPractice(current ? checkPlan(current) : null);
    if (practiced && !attachedBrowser(target)) await runDrills(practiced);
  }

  async function approve() {
    if (!plan) return;
    setBusy("approve");
    fail("");
    try {
      let current = project;
      if (!plan.approved) {
        const certified = await call(CMD.CERTIFY_QUALIFICATION, {});
        if (!certified.ok || !(certified as QualificationProject).certification_current) {
          if (certified.ok) setProject(certified as QualificationProject);
          fail(
            "OpenAdapt can't approve this workflow yet. Open the exact checks to see what's still open.",
            String(certified.error || ""),
          );
          return;
        }
        current = certified as QualificationProject;
        setProject(current);
      }
      if (current && !current.graph.bundle.encrypted) {
        const sealed = await engineInvoke<{ ok: boolean; workflow_id?: string; error?: string }>(
          CMD.SEAL_QUALIFICATION_WORKFLOW,
          { workflow_id: activeId.current },
        );
        if (!sealed.ok || !sealed.workflow_id) {
          fail("OpenAdapt approved the workflow but couldn't lock this version.", String(sealed.error || ""));
          return;
        }
        setApprovedId(sealed.workflow_id);
        onReplaced?.(sealed.workflow_id);
        return;
      }
      setApprovedId(activeId.current);
    } catch (error) {
      fail("OpenAdapt couldn't approve this workflow.", String(error));
    } finally {
      setBusy(null);
    }
  }

  const missingPins = (proposal?.pins ?? []).filter((pin) => pin.status === "missing");
  const appMissing = missingPins.some((pin) => pin.kind === "application" || pin.kind === "environment");
  const foundState = (state: StepState): StepState =>
    !plan?.hasProject && state === "done" ? "todo" : state;

  const firstThreeDone =
    plan !== null &&
    plan.hasProject &&
    [plan.changes, plan.rightRecord, plan.recordCheck].every(
      (state) => state === "done" || state === "not_needed",
    );
  const valuesReady = inputs.every(
    (input) => !input.required || (values[input.name] ?? "").trim() !== "",
  );
  const approved = approvedId !== null || (plan?.approved && plan.sealed);

  // Test values and where the practice item runs: filled in from the
  // recording, folded, and changeable.
  const testSettings = plan ? (
    <details className="technical">
      <summary>{t("check_it.change_test_values")}</summary>
      <div className="technical-body">
        {inputs.length > 0 && (
          <div className="single-form">
            {inputs.map((input) => (
              <Field
                key={input.name}
                label={sentenceCase(humanizeInput(input.name))}
                hint={input.example != null ? t("check_it.from_recording") : undefined}
                htmlFor={`${idPrefix}-value-${input.name}`}
              >
                <input
                  id={`${idPrefix}-value-${input.name}`}
                  className="input"
                  value={values[input.name] ?? ""}
                  onChange={(event) =>
                    setValues({ ...values, [input.name]: event.target.value })
                  }
                />
              </Field>
            ))}
          </div>
        )}
        {target && (
          <ExecutionTargetForm
            target={target}
            onChange={setTarget}
            idPrefix={`${idPrefix}-target`}
            disabled={busy !== null}
          />
        )}
        <Field
          label={t("run_it.deployment_label")}
          hint={t("check_it.deployment_hint")}
          htmlFor={`${idPrefix}-config`}
        >
          <input
            id={`${idPrefix}-config`}
            className="input mono"
            value={deploymentConfig}
            disabled={busy !== null}
            spellCheck={false}
            placeholder="/path/to/deployment.yaml"
            onChange={(event) => setDeploymentConfig(event.target.value)}
          />
        </Field>
      </div>
    </details>
  ) : null;

  const learned = setup?.record_check.found ? setup.record_check : null;
  // The three questions replace the parts when OpenAdapt learned the record
  // check. Without one, or after "Change", the parts ask it instead.
  const guided = learned !== null && !manual;
  const agentAnswered = Boolean(
    setup &&
      (setup.answers.record_check?.by === "agent" || setup.answers.values?.by === "agent"),
  );
  const isChanging = (name: string, proposed: boolean) =>
    changing ? changing.has(name) : proposed;
  // Without the engine's proposals, every typed value changes per item.
  const valueRows: CheckSetup["values"] =
    setup?.values ??
    inputs.map((input) => ({
      name: input.name,
      example: input.example,
      changes: true,
      why: "You typed it while recording.",
    }));
  const practicePassed = plan?.practiceState === "done";
  const checksPassed = practicePassed && plan?.drillsState === "done";
  const q2State: StepState = checksPassed ? "done" : "todo";
  const answeredBy = (answer?: { by: "person" | "agent" }) =>
    answer
      ? answer.by === "agent"
        ? t("check_it.agent_answered_yes")
        : t("check_it.you_answered_yes")
      : "";

  return (
    <div className="content simple">
      <PageHead
        title={name ? t("check_it.title_named", { name }) : t("check_it.title_default")}
        sub={
          learned && !manual
            ? t("check_it.sub_guided")
            : t("check_it.sub_manual")
        }
        action={
          <Button size="sm" onClick={() => onExactChecks(activeId.current)}>
            {t("check_it.advanced_exact")}
          </Button>
        }
      />

      {loadError && (
        <Callout tone="warn" title={t("check_it.load_error_title")}>
          {loadError}
          <div className="callout-actions">
            <Button size="sm" onClick={() => void load()}>
              {t("common.try_again")}
            </Button>
          </div>
        </Callout>
      )}
      {busy === "loading" && !plan && <p className="simple-sub">{t("check_it.reading_recording")}</p>}

      {issue && (
        <div className="notice warn" role="alert">
          <Icon name="attention" />
          <div>
            <span>{issue}</span>
            {issueDetail && (
              <TechnicalDetails>
                <p className="mono technical-text">{issueDetail}</p>
              </TechnicalDetails>
            )}
          </div>
        </div>
      )}

      {plan && agentAnswered && !approved && (
        <Callout tone="info" title={t("check_it.agent_callout_title")}>
          {t("check_it.agent_callout_body")}
        </Callout>
      )}

      {plan && (
        <div className="check-list">
          {guided && learned ? (
            <CheckSection
              index={1}
              title={t("check_it.q1_title")}
              state={firstThreeDone ? "done" : "todo"}
              doneWord={t("ui.judgment.yes")}
            >
              <LearnedCheck
                learned={learned}
                plan={plan}
                quiet={setup?.quiet_steps ?? null}
                where={targetSummary(target)}
              />
              {firstThreeDone ? (
                <p className="simple-sub">{answeredBy(setup?.answers.record_check)}</p>
              ) : (
                <div className="check-actions">
                  <Button
                    variant="primary"
                    disabled={busy !== null}
                    onClick={() => void acceptRecordCheck()}
                  >
                    {busy === "confirm" ? t("teach.saving") : t("check_it.yes_use_check")}
                  </Button>
                  <Button variant="ghost" disabled={busy !== null} onClick={() => setManual(true)}>
                    {t("check_it.change_button")}
                  </Button>
                </div>
              )}
            </CheckSection>
          ) : (
            <>
              <CheckSection index={1} title={t("check_it.part1_title")} state={foundState(plan.changes)}>
                {plan.writes.length === 0 && plan.unproven.length === 0 ? (
                  <p>
                    This workflow only reads. None of its steps saves anything, so there's
                    no record to check.
                  </p>
                ) : plan.writes.length === 0 ? (
                  <p>
                    OpenAdapt can't tell yet whether this workflow saves anything, so it
                    won't treat it as a workflow that only reads.
                  </p>
                ) : (
                  <>
                    <ul className="write-list">
                      {plan.writes.map((step) => (
                        <li key={step.id}>
                          <strong>{step.caption}</strong>
                          {step.effects.map((effect) => (
                            <span key={effect}>{effect}</span>
                          ))}
                        </li>
                      ))}
                    </ul>
                    {plan.readCount > 0 && (
                      <p className="simple-sub">
                        {plan.readCount} other step{plan.readCount === 1 ? " only reads or moves" : "s only read or move"}{" "}
                        around in the app.
                      </p>
                    )}
                  </>
                )}
                {plan.unproven.length > 0 && (
                  <div className="unproven-steps">
                    <p className="simple-sub">
                      {plan.writes.length === 0
                        ? `${plan.unproven.length} step${plan.unproven.length === 1 ? "" : "s"} might change something.`
                        : `OpenAdapt can't tell yet whether ${plan.unproven.length} other step${plan.unproven.length === 1 ? "" : "s"} change${plan.unproven.length === 1 ? "s" : ""} anything.`}{" "}
                      Before you approve the workflow, say what each one does in Advanced:
                      exact checks.
                    </p>
                    <details className="technical">
                      <summary>
                        Show {plan.unproven.length === 1 ? "it" : `the ${plan.unproven.length} steps`}
                      </summary>
                      <ul className="technical-body">
                        {plan.unproven.map((step) => (
                          <li key={step.id}>{step.caption}</li>
                        ))}
                      </ul>
                    </details>
                  </div>
                )}
              </CheckSection>

              <CheckSection
                index={2}
                title={t("check_it.part2_title")}
                state={foundState(plan.rightRecord)}
              >
                {plan.writes.length === 0 && plan.unproven.length > 0 && (
                  <p>
                    This depends on part 1. Once OpenAdapt knows which step saves,
                    it asks how to recognize the right record.
                  </p>
                )}
                {/* Saving steps that check the record the same way say it once. */}
                {armedIdentityGroups(plan.writes).map((group) => (
                  <div className="check-detail" key={`armed-${group.text}`}>
                    <p>{group.text}</p>
                    {group.count > 1 && (
                      <p className="check-detail-count">For each of its {group.count} saving steps.</p>
                    )}
                  </div>
                ))}
                {plan.writes.filter((step) => !step.identityArmed).map((step) => (
                  <div className="check-detail" key={step.id}>
                    <p>{step.identityText}</p>
                    {!step.identityArmed && step.canArm && plan.hasProject && (
                      <Button size="sm" disabled={busy !== null} onClick={() => void armIdentity(step)}>
                        {busy === "arm" ? "Saving…" : "Use the record details OpenAdapt saw"}
                      </Button>
                    )}
                    {!step.identityArmed && !step.canArm && (
                      <p className="question">
                        OpenAdapt didn't see the record's name or ID on the screen
                        where it saves. Show the workflow again with the record's name
                        or ID visible before you save, or set this up in the exact
                        checks.
                      </p>
                    )}
                  </div>
                ))}
              </CheckSection>

              <CheckSection
                index={3}
                title={t("check_it.part3_title")}
                state={foundState(plan.recordCheck)}
              >
                {plan.writes.length === 0 && plan.unproven.length > 0 && (
                  <p>
                    This depends on part 1. Once OpenAdapt knows which step saves,
                    it asks how to confirm the save.
                  </p>
                )}
                {plan.writes.map((step) => (
                  <div className="check-detail" key={step.id}>
                    <p>{step.checkText}</p>
                    {!step.checked && plan.hasProject && (
                      <EffectQuestion
                        idPrefix={`${idPrefix}-${step.id}`}
                        inputs={inputs}
                        busy={busy !== null}
                        onSave={(answer) => void bindEffect(step, answer)}
                      />
                    )}
                    {!step.checked && !plan.hasProject && step.hasRecordChecks && (
                      <p className="question">
                        OpenAdapt will read the saved record back to check the
                        entries listed in part 1. Confirm the parts above to set
                        up how it reads the record.
                      </p>
                    )}
                    {!step.checked && !plan.hasProject && !step.hasRecordChecks && (
                      <p className="question">
                        OpenAdapt didn't see where this save lands in your system,
                        so it will ask you a few questions about it. Start the check
                        first.
                      </p>
                    )}
                  </div>
                ))}
                {/* Nobody can vouch for "what it changes" while OpenAdapt can't
                    say which step saves; that answer goes in the exact checks. */}
                {(!plan.hasProject || plan.changes === "todo") &&
                  !(plan.writes.length === 0 && plan.unproven.length > 0) && (
                  <div className="check-actions">
                    <Button
                      variant="primary"
                      disabled={busy !== null}
                      onClick={() => void confirmFound()}
                    >
                      {busy === "confirm" ? t("teach.saving") : t("check_it.looks_right")}
                    </Button>
                  </div>
                )}
                {missingPins.length > 0 && (
                  <div className="missing-answers">
                    <h3>OpenAdapt needs a few answers</h3>
                    <ul>
                      {missingPins.map((pin) => (
                        <li key={pin.kind}>{missingPinQuestion(pin)}</li>
                      ))}
                    </ul>
                    {!appMissing && !plan.hasProject && (
                      <div className="check-actions">
                        <Button
                          variant="primary"
                          disabled={busy !== null}
                          onClick={() => void useRecordedApp()}
                        >
                          Start the check with the app from your recording
                        </Button>
                        <span className="simple-sub">
                          Then answer the questions above for each save.
                        </span>
                      </div>
                    )}
                    {appMissing && (
                      <div className="single-form">
                        <Field label="App name" htmlFor={`${idPrefix}-app`}>
                          <input
                            id={`${idPrefix}-app`}
                            className="input"
                            value={appName}
                            placeholder="The app's name"
                            onChange={(event) => setAppName(event.target.value)}
                          />
                        </Field>
                        <Field label="Version (if you know it)" htmlFor={`${idPrefix}-version`}>
                          <input
                            id={`${idPrefix}-version`}
                            className="input"
                            value={appVersion}
                            onChange={(event) => setAppVersion(event.target.value)}
                          />
                        </Field>
                        <Button
                          size="sm"
                          variant="primary"
                          disabled={busy !== null || !appName.trim()}
                          onClick={() => void setUpApp()}
                        >
                          Save the app details
                        </Button>
                      </div>
                    )}
                  </div>
                )}
              </CheckSection>

            </>
          )}

          <CheckSection
            index={guided ? 2 : 4}
            title={t("check_it.values_title")}
            state={q2State}
            doneWord={t("check_it.passed")}
            isPassed
          >
            {valueRows.length > 0 ? (
              <>
                <p>
                  Every value you typed while recording is an input. Untick one
                  that is the same on every item: OpenAdapt then fills in the
                  recorded value each time.
                </p>
                <ul className="value-choices">
                  {valueRows.map((item) => (
                    <li key={item.name}>
                      <label>
                        <input
                          type="checkbox"
                          checked={isChanging(item.name, item.changes)}
                          disabled={busy !== null || checksPassed || !setup}
                          onChange={(event) => {
                            const next = new Set(
                              valueRows
                                .filter((value) => isChanging(value.name, value.changes))
                                .map((value) => value.name),
                            );
                            if (event.target.checked) next.add(item.name);
                            else next.delete(item.name);
                            setChanging(next);
                          }}
                        />
                        <span>
                          <strong>{sentenceCase(humanizeInput(item.name))}</strong>
                          {item.example != null && <span className="mono"> “{String(item.example)}”</span>}
                          <small>{item.why}</small>
                        </span>
                      </label>
                    </li>
                  ))}
                </ul>
              </>
            ) : (
              <p>This workflow takes no values: every item is the same.</p>
            )}
            <div className="check-dry-run">
              <h3>{t("check_it.dry_run.title")}</h3>
              <p className="simple-sub">{t("check_it.dry_run.sub")}</p>
              <Button disabled={busy !== null || !valuesReady || !target}
                onClick={() => void checkWithoutSaving()}>
                {busy === "dry_run" ? t("check_it.dry_run.busy") : t("check_it.dry_run.title")}
              </Button>
              {dryRunCurrent && dryRunNote && <p role="status" className="result-line">{dryRunNote}</p>}
              {dryRunCurrent && dryRun?.dry_run?.checks.some((check) => check.passed) && (
                <ul aria-label="Checks that passed">
                  {Array.from(new Set(dryRun.dry_run.checks.filter((check) => check.passed)
                    .map((check) => check.code === "right_record" ? "Right-record identity passed."
                      : ({ guard_passed: "The declared guard passed.",
                           wait_until_passed: "The declared readiness predicate passed.",
                           starting_state_settled: "The starting screen settled.",
                           no_input_delivered: "No application input was delivered.",
                           stopped_before_delivery: "The declared save boundary was reached." } as Record<string, string>)[check.detail])
                    .filter((label): label is string => Boolean(label))))
                    .map((label) => <li key={label}>{label}</li>)}
                </ul>
              )}
              {dryRunCurrent && dryRun?.dry_run?.reached_boundary && (
                <p>Declared changes: {joinPlain(plan.writes.map((step) => step.caption))}.
                  The test values shown here describe the declared save. The check does
                  not confirm saved values or qualify the workflow.</p>
              )}
            </div>
            <p className="simple-sub">
              For qualification, OpenAdapt does the workflow once with these test values in{" "}
              {targetSummary(target)}
              {deploymentConfig.trim() ? ", with your deployment settings file" : ""}.
              It saves for real, so it shows you the filled form and waits for
              your OK first. Then it runs {plan.drills.length || 5} safety drills
              on its own; a drill never saves.
            </p>
            {attachedBrowser(target) && (
              <p className="simple-sub">
                It starts from the screen your signed-in browser shows. Open the
                screen where the workflow starts first.
              </p>
            )}
            {!checksPassed && testSettings}
            {practiceNote && <p className="result-line">{practiceNote}</p>}
            {plan.drills.length > 0 && (
              <details className="technical" open={!checksPassed && practicePassed}>
                <summary>
                  {plan.drills.every((drill) => drill.status === "not_run")
                    ? `The ${plan.drills.length} safety drills`
                    : `Safety drills: ${plan.drills.filter((drill) => drill.status === "passed").length} of ${plan.drills.length} passed`}
                </summary>
                <ul className="drill-list technical-body">
                  {plan.drills.map((drill: CaseView) => (
                    <li key={drill.id}>
                      <Status
                        tone={drill.status === "passed" ? "ok" : drill.status === "failed" ? "warn" : "neutral"}
                        icon={drill.status === "passed" ? "check" : drill.status === "failed" ? "attention" : "ring"}
                      >
                        {drill.label}
                      </Status>
                      <span>{drill.explanation}</span>
                    </li>
                  ))}
                </ul>
              </details>
            )}
            {drillNote && <p className="result-line">{drillNote}</p>}
            {!checksPassed && (
              <div className="check-actions">
                {!practicePassed ? (
                  <Button
                    variant="primary"
                    disabled={busy !== null || !firstThreeDone || !valuesReady || !target}
                    onClick={() => void practiceWithValues()}
                  >
                    {busy === "practice"
                      ? t("check_it.practice.running")
                      : busy === "drills"
                        ? t("check_it.drills.running")
                        : t("check_it.practice.button")}
                  </Button>
                ) : (
                  <Button disabled={busy !== null} onClick={() => void runDrills()}>
                    {busy === "drills"
                      ? t("check_it.drills.running")
                      : attachedBrowser(target)
                        ? t("check_it.drills.next")
                        : t("check_it.drills.run")}
                  </Button>
                )}
                {!firstThreeDone && (
                  <span className="simple-sub">
                    {guided ? t("check_it.answer_first") : t("check_it.confirm_first_three")}
                  </span>
                )}
              </div>
            )}
          </CheckSection>

          <CheckSection
            index={guided ? 3 : 5}
            title={t("check_it.approve.title")}
            doneWord={t("check_it.approve.done")}
            state={approved ? "done" : "todo"}
            fold={false}
          >
            {approved ? (
              <div className="approved">
                <Status tone="ok" icon="check">
                  {t("check_it.approve.status_locked")}
                </Status>
                <p>{t("check_it.approve.locked_body")}</p>
                <Button variant="primary" onClick={() => onRun(approvedId ?? activeId.current)}>
                  {t("run_it.title_default")}
                </Button>
              </div>
            ) : (
              <>
                <p>{t("check_it.approve.intro")}</p>
                {checksPassed && (
                  <details className="technical">
                    <summary>{t("check_it.approve.what_approving")}</summary>
                    <ul className="technical-body">
                      {learned && (
                        <li>
                          {t("check_it.approve.record_check_line", { read: learned.read })}{" "}
                          {answeredBy(setup?.answers.record_check)}
                        </li>
                      )}
                      {setup && setup.values.length > 0 && (
                        <li>
                          {t("check_it.approve.changes_line", {
                            items:
                              setup.values
                                .filter((item) => item.changes)
                                .map((item) => humanizeInput(item.name))
                                .join(", ") || t("check_it.approve.nothing"),
                          })}{" "}
                          {setup.answers.values?.by === "agent" ? t("check_it.approve.agent_answered") : ""}
                        </li>
                      )}
                      <li>{t("check_it.approve.practice_passed")}</li>
                      <li>{t("check_it.approve.drills_passed", { count: plan.drills.length })}</li>
                    </ul>
                  </details>
                )}
                {plan.blockers.length > 0 && (
                  <TechnicalDetails>
                    <p>{t("check_it.approve.still_open")}</p>
                    <ul className="technical-text">
                      {plan.blockers.slice(0, 8).map((blocker) => (
                        <li key={blocker}>{blocker}</li>
                      ))}
                    </ul>
                  </TechnicalDetails>
                )}
                <div className="check-actions">
                  <Button
                    variant="primary"
                    disabled={busy !== null || !checksPassed}
                    onClick={() => void approve()}
                  >
                    {busy === "approve" ? t("check_it.approve.approving") : t("check_it.approve.button")}
                  </Button>
                </div>
              </>
            )}
          </CheckSection>
        </div>
      )}
      {plan && <p className="fine-print">{t("check_it.fine_print")}</p>}
    </div>
  );
}
