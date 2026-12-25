// One task per recording. Checking and approving a task makes new versions of
// it (the sealed, approved one is a new version), so the Tasks screen shows the
// newest version of each recording and adds up what every version did.

import { getActiveLocale, t as coreT, tp as coreTp } from "../i18n/core";
import type { ResultCounts, ResultsSummary, Workflow } from "./types";

export interface Task {
  /** Stable key: the recording the versions came from. */
  key: string;
  /** The newest version: the one Check it and Run it act on. */
  current: Workflow;
  versions: Workflow[];
  openItems: number;
  teachingItems: number;
  blocked: boolean;
}

export type NextStep = "show" | "check" | "run" | "needs";

export interface TaskStatus {
  word: string;
  tone: "ok" | "warn" | "neutral";
  icon: "check" | "attention" | "ring" | "half" | "play" | "search";
  next: NextStep;
  nextLabel: string;
  detail: string;
}

function newer(left: Workflow, right: Workflow): number {
  const version = (right.version ?? 1) - (left.version ?? 1);
  if (version !== 0) return version;
  return String(right.updated_at ?? "").localeCompare(String(left.updated_at ?? ""));
}

export function groupTasks(workflows: Workflow[]): Task[] {
  const groups = new Map<string, Workflow[]>();
  for (const workflow of workflows) {
    const key = workflow.capture_id || workflow.id;
    groups.set(key, [...(groups.get(key) ?? []), workflow]);
  }
  return [...groups.entries()]
    .map(([key, versions]) => {
      const sorted = [...versions].sort(newer);
      return {
        key,
        current: sorted[0],
        versions: sorted,
        openItems: sorted.reduce(
          (sum, item) => sum + (item.open_items ?? 0) + (item.open_halts ?? 0),
          0,
        ),
        teachingItems: sorted.reduce((sum, item) => sum + (item.teaching_items ?? 0), 0),
        blocked: sorted.some((item) => item.blocked),
      };
    })
    .sort((left, right) => {
      // What needs a person comes first, then what is ready to run.
      const rank = priority(left) - priority(right);
      if (rank !== 0) return rank;
      return String(right.current.updated_at ?? "").localeCompare(
        String(left.current.updated_at ?? ""),
      );
    });
}

function priority(task: Task): number {
  if (task.blocked || task.openItems > 0) return 0;
  const readiness = task.current.readiness ?? "new";
  return readiness === "ready" ? 1 : readiness === "checking" ? 2 : 3;
}

/**
 * One status word and one next step for a task card.
 *
 * `onlyProblems` is true only when this computer applies "Only ask a person
 * about problems" to the task (the engine reports the switch as "on").
 */
export function taskStatus(
  task: Task,
  { onlyProblems = false }: { onlyProblems?: boolean } = {},
): TaskStatus {
  const locale = getActiveLocale();
  const tr = (key: string) => coreT(key, undefined, { locale });
  if (task.blocked) {
    return {
      word: tr("lib.tasks.blocked.word"),
      tone: "warn",
      icon: "search",
      next: "needs",
      nextLabel: tr("run_it.open_needs_you"),
      detail: tr("lib.tasks.blocked.detail"),
    };
  }
  if (task.teachingItems > 0) {
    return {
      word: tr("lib.tasks.fix.word"),
      tone: "warn",
      icon: "attention",
      next: "show",
      nextLabel: tr("welcome.step1.title"),
      detail: tr("lib.tasks.fix.detail"),
    };
  }
  if (task.openItems > 0) {
    return {
      word: tr("needs_you.title"),
      tone: "warn",
      icon: "attention",
      next: "needs",
      nextLabel: tr("run_it.open_needs_you"),
      detail: coreTp("lib.tasks.open_items", task.openItems, undefined, { locale }),
    };
  }
  const readiness = task.current.readiness ?? "new";
  if (readiness === "ready") {
    return {
      word: tr("run_it.status.ready"),
      tone: "ok",
      icon: "play",
      next: "run",
      nextLabel: tr("run_it.title_default"),
      detail: onlyProblems
        ? tr("lib.tasks.ready.detail_problems")
        : tr("lib.tasks.ready.detail_default"),
    };
  }
  if (readiness === "checking") {
    return {
      word: tr("lib.tasks.checking.word"),
      tone: "neutral",
      icon: "half",
      next: "check",
      nextLabel: tr("lib.tasks.checking.next"),
      detail: tr("lib.tasks.checking.detail"),
    };
  }
  return {
    word: tr("lib.tasks.unchecked.word"),
    tone: "neutral",
    icon: "ring",
    next: "check",
    nextLabel: tr("run_it.check_it"),
    detail: tr("lib.tasks.unchecked.detail"),
  };
}

const EMPTY: Required<Pick<ResultCounts, "saved_without_person">> & ResultCounts = {
  done_checked: 0,
  saved_without_person: 0,
  needed_person: 0,
  waiting: 0,
  wrong_record_prevented: 0,
  done_by_person: 0,
  skipped: 0,
  declined: 0,
  items: 0,
};

/** Add up the result counts of every version of one task. */
export function taskCounts(task: Task, summary: ResultsSummary | null): ResultCounts {
  const total = { ...EMPTY };
  if (!summary) return total;
  for (const version of task.versions) {
    const counts = summary.tasks[version.id];
    if (!counts) continue;
    for (const key of Object.keys(EMPTY) as (keyof typeof EMPTY)[]) {
      total[key] += counts[key] ?? 0;
    }
  }
  return total;
}
