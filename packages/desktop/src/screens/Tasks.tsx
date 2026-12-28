// Tasks: the home screen. One card per task, each with one status word and
// one next step (Show it, Check it, or Run it). Everything else for a task is
// one click deeper under "More".
import { useEffect, useState } from "react";
import { useT } from "../i18n/context";
import { onlyProblemsComeToYou } from "../lib/approvalMode";
import { CMD, engineInvoke, engineTry, openExternal } from "../lib/engine";
import { resultCopy } from "../lib/outcomes";
import { groupTasks, taskCounts, taskStatus, type Task } from "../lib/tasks";
import type { ApprovalModeState, ResultsSummary, Workflow } from "../lib/types";
import { ApprovalSwitch } from "../ui/ApprovalSwitch";
import { Button } from "../ui/primitives";
import {
  ChoiceButton,
  PageHead,
  Status,
  iconForTone,
} from "../ui/simple";

export interface TaskActions {
  onShow: () => void;
  onSample: () => void;
  onCheck: (workflowId: string) => void;
  onRun: (workflowId: string) => void;
  onNeedsYou: () => void;
  onWatch: (workflowId: string) => void;
  onExactChecks: (workflowId: string) => void;
  onTeach: (workflowId: string) => void;
}

function LastResult({ workflow }: { workflow: Workflow }) {
  const { t } = useT();
  if (!workflow.last_result) return null;
  // Only the label shows here, and no label claims anything about a write.
  const copy = resultCopy({ key: workflow.last_result, nothingWritten: false });
  return (
    <span className="task-meta-item">
      {t("tasks.last_run")}{" "}
      <Status tone={copy.tone} icon={iconForTone(copy.tone)}>{copy.label}</Status>
    </span>
  );
}

function TaskCard({
  task,
  summary,
  actions,
  mode,
  modeBusy,
  onTurnOff,
}: {
  task: Task;
  summary: ResultsSummary | null;
  actions: TaskActions;
  mode: ApprovalModeState | null;
  modeBusy: boolean;
  onTurnOff: () => void;
}) {
  const { t, tp } = useT();
  const status = taskStatus(task, { onlyProblems: onlyProblemsComeToYou(mode) });
  const counts = taskCounts(task, summary);
  const id = task.current.id;
  const description = task.current.task?.trim();
  const go = () => {
    if (status.next === "run") actions.onRun(id);
    else if (status.next === "check") actions.onCheck(id);
    else if (status.next === "needs") actions.onNeedsYou();
    else actions.onTeach(id);
  };
  return (
    <article className="task-card" aria-label={task.current.name}>
      <div className="task-main">
        <div className="task-title-row">
          <h2>{task.current.name}</h2>
          <Status tone={status.tone} icon={status.icon}>
            {status.word}
          </Status>
        </div>
        {description && description !== task.current.name && (
          <p className="task-description">{description}</p>
        )}
        <p className="task-detail">{status.detail}</p>
        <div className="task-meta">
          <LastResult workflow={task.current} />
          <span className="task-meta-item tnum">
            {tp("tasks.steps", task.current.steps)}
          </span>
          {task.current.version != null && (
            <span className="task-meta-item mono tnum">v{task.current.version}</span>
          )}
          {counts.done_checked > 0 && (
            <span className="task-meta-item tnum">
              {tp("tasks.done_checked", counts.done_checked)}
            </span>
          )}
          {counts.wrong_record_prevented > 0 && (
            <span className="task-meta-item tnum">
              {tp("tasks.prevented", counts.wrong_record_prevented)}
            </span>
          )}
        </div>
        {mode && (
          <ApprovalSwitch
            mode={mode}
            busy={modeBusy}
            onTurnOff={onTurnOff}
            onOpenCloud={() => {
              if (mode.cloud_url) void openExternal(mode.cloud_url);
            }}
          />
        )}
        <details className="task-more">
          <summary>{t("common.more")}</summary>
          <div className="task-more-body">
            <Button size="sm" onClick={() => actions.onWatch(id)}>
              {t("tasks.see_last_run")}
            </Button>
            <Button size="sm" onClick={() => actions.onExactChecks(id)}>
              {t("tasks.exact_checks")}
            </Button>
            <Button size="sm" onClick={() => actions.onTeach(id)}>
              {t("tasks.teach_fix")}
            </Button>
            {status.next !== "check" && (
              <Button size="sm" onClick={() => actions.onCheck(id)}>
                {t("tasks.check_again")}
              </Button>
            )}
            <Button size="sm" onClick={actions.onShow}>
              {t("tasks.show_again")}
            </Button>
          </div>
        </details>
      </div>
      <div className="task-action">
        <Button className="btn-soft" onClick={go}>
          {status.nextLabel}
        </Button>
      </div>
    </article>
  );
}

export function Tasks({
  attention,
  ...actions
}: TaskActions & { attention: number }) {
  const { t } = useT();
  const [workflows, setWorkflows] = useState<Workflow[] | null>(null);
  const [summary, setSummary] = useState<ResultsSummary | null>(null);
  const [modes, setModes] = useState<Record<string, ApprovalModeState>>({});
  const [modeBusy, setModeBusy] = useState<string | null>(null);
  const [modeError, setModeError] = useState("");

  useEffect(() => {
    void (async () => {
      const [list, results] = await Promise.all([
        engineTry<Workflow[]>(CMD.GET_WORKFLOWS, {}, []),
        engineTry<ResultsSummary | null>(CMD.GET_RESULTS_SUMMARY, {}, null),
      ]);
      const next = Array.isArray(list) ? list : [];
      setWorkflows(next);
      setSummary(results && results.ok ? results : null);
      // The switch belongs to one checked version, so only a task that is
      // ready to run shows it.
      const ready = groupTasks(next).filter((task) => task.current.readiness === "ready");
      const answers = await Promise.all(
        ready.map((task) =>
          engineTry<ApprovalModeState | null>(
            CMD.GET_APPROVAL_MODE,
            { workflow_id: task.current.id, requirements: true },
            null,
          ),
        ),
      );
      const found: Record<string, ApprovalModeState> = {};
      for (const answer of answers) {
        if (answer && answer.ok && answer.visible) found[answer.workflow_id] = answer;
      }
      setModes(found);
    })();
  }, [attention]);

  async function turnOff(workflowId: string) {
    setModeBusy(workflowId);
    setModeError("");
    try {
      const response = await engineInvoke<{
        ok: boolean;
        error?: string;
        mode?: ApprovalModeState;
      }>(CMD.TURN_OFF_APPROVAL_MODE, { workflow_id: workflowId });
      if (!response.ok) {
        setModeError(response.error || t("tasks.switch_off_error"));
        return;
      }
      const mode = response.mode;
      if (mode && mode.ok) {
        setModes((current) => ({
          ...current,
          [workflowId]: { ...mode, requirements: current[workflowId]?.requirements },
        }));
      }
    } catch (error) {
      setModeError(String(error));
    } finally {
      setModeBusy(null);
    }
  }

  const tasks = groupTasks(workflows ?? []);

  return (
    <div className="content simple">
      <PageHead
        title={t("tasks.title")}
        action={
          tasks.length > 0 ? (
            <Button variant="primary" onClick={actions.onShow}>
              {t("tasks.record_button")}
            </Button>
          ) : undefined
        }
      />

      {workflows === null ? (
        <p className="simple-sub">{t("common.loading")}</p>
      ) : tasks.length === 0 ? (
        <section className="first-task" aria-label={t("tasks.empty_aria")}>
          <h2>{t("tasks.empty_title")}</h2>
          <p>{t("tasks.empty_body")}</p>
          <div className="choice-row">
            <ChoiceButton
              tone="primary"
              title={t("tasks.empty_show_title")}
              sub={t("tasks.empty_show_sub")}
              onClick={actions.onShow}
            />
            <ChoiceButton
              title={t("tasks.empty_sample_title")}
              sub={t("tasks.empty_sample_sub")}
              onClick={actions.onSample}
            />
          </div>
        </section>
      ) : (
        <div className="task-list">
          {modeError && (
            <div className="notice warn" role="status">
              <span>{modeError}</span>
            </div>
          )}
          {tasks.map((task) => (
            <TaskCard
              key={task.key}
              task={task}
              summary={summary}
              actions={actions}
              mode={modes[task.current.id] ?? null}
              modeBusy={modeBusy === task.current.id}
              onTurnOff={() => void turnOff(task.current.id)}
            />
          ))}
        </div>
      )}
    </div>
  );
}
