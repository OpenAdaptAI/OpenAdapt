// Results: what got done and checked, what needed a person, what OpenAdapt
// prevented, and an estimate of time saved that shows its own baseline.
//
// Only items whose run read the record back (transaction outcome VERIFIED)
// count as done. The time estimate uses minutes per item that the reader can
// change; the default is the length of their own recording of the task.
import { useEffect, useMemo, useState } from "react";
import { useT } from "../i18n/context";
import {
  SWITCH_LABEL,
  confirmedButNeedsLook,
  offReasonSentence,
  shortDate,
  switchStatus,
} from "../lib/approvalMode";
import { CMD, engineTry } from "../lib/engine";
import { plainResult, resultCopy } from "../lib/outcomes";
import { groupTasks, taskCounts } from "../lib/tasks";
import type { ResultsSummary, SwitchSummary, Workflow } from "../lib/types";
import {
  PageHead,
  StatTile,
  Status,
  formatDuration,
  iconForTone,
  relativeTime,
} from "../ui/simple";

const BASELINE_KEY = "openadapt.desktop.results.minutes-per-item.v1";

function loadBaselines(): Record<string, number> {
  try {
    const raw = window.localStorage.getItem(BASELINE_KEY);
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function saveBaselines(value: Record<string, number>) {
  try {
    window.localStorage.setItem(BASELINE_KEY, JSON.stringify(value));
  } catch {
    /* a storage-restricted window still works for this session */
  }
}

export function Results({ onNeedsYou }: { onNeedsYou: () => void }) {
  const { t } = useT();
  const [summary, setSummary] = useState<ResultsSummary | null>(null);
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [minutes, setMinutes] = useState<Record<string, number>>(loadBaselines);

  useEffect(() => {
    void (async () => {
      const [results, list] = await Promise.all([
        engineTry<ResultsSummary | null>(CMD.GET_RESULTS_SUMMARY, {}, null),
        engineTry<Workflow[]>(CMD.GET_WORKFLOWS, {}, []),
      ]);
      setSummary(results && results.ok ? results : null);
      setWorkflows(Array.isArray(list) ? list : []);
      setLoaded(true);
    })();
  }, []);

  const rows = useMemo(
    () =>
      groupTasks(workflows).map((task) => {
        const counts = taskCounts(task, summary);
        const recorded = task.versions.find((item) => item.demo_seconds)?.demo_seconds ?? null;
        const chosen = minutes[task.key];
        const perItemSeconds =
          typeof chosen === "number" && chosen > 0 ? chosen * 60 : recorded;
        return {
          task,
          counts,
          recorded,
          perItemSeconds,
          custom: typeof chosen === "number" && chosen > 0,
          saved: perItemSeconds ? counts.done_checked * perItemSeconds : null,
        };
      }),
    [workflows, summary, minutes],
  );

  const total = summary?.total;
  const withoutPerson = total?.saved_without_person ?? 0;
  const recentItems = (summary?.recent ?? []).slice(0, 20);
  // "No person" marks an item Flow saved with every check passed; "Went to a
  // person" a confirmed save that still waits for one. Nothing else is tagged.
  const recentTags = recentItems.map((item) => {
    const closedByPerson =
      item.status === "confirmed_saved" || item.status === "done_by_person";
    if (item.saved_without_person) return t("results.tag.no_person");
    if (confirmedButNeedsLook(item) && !closedByPerson) return t("results.tag.went_to_person");
    return null;
  });
  const switches = summary?.switches ?? [];
  const savedSeconds = rows.reduce((sum, row) => sum + (row.saved ?? 0), 0);
  const anyEstimate = rows.some((row) => row.saved !== null && row.counts.done_checked > 0);

  function setTaskMinutes(key: string, value: string) {
    const next = { ...minutes };
    const number = Number(value);
    if (value === "" || !Number.isFinite(number) || number <= 0) delete next[key];
    else next[key] = Math.min(600, number);
    setMinutes(next);
    saveBaselines(next);
  }

  if (!loaded) {
    return (
      <div className="content simple">
        <PageHead title={t("results.title")} />
        <p className="simple-sub">{t("common.loading")}</p>
      </div>
    );
  }

  if (!total || total.items === 0) {
    return (
      <div className="content simple">
        <PageHead
          title={t("results.title")}
          sub={t("results.sub")}
        />
        <div className="calm-empty">
          <Status tone="neutral" icon="ring">
            {t("results.empty_status")}
          </Status>
          <p>{t("results.empty_body")}</p>
        </div>
      </div>
    );
  }

  return (
    <div className="content simple wide">
      <PageHead
        title={t("results.title")}
        sub={t("results.sub")}
      />

      <div className="stats">
        <StatTile
          label={t("results.tile.done_label")}
          icon="check"
          tone="ok"
          value={total.done_checked}
          note={
            withoutPerson > 0 ? (
              <>
                {t("results.tile.done_note_prefix")}{" "}
                <span className="stat-sub">
                  {t("results.tile.done_without_person", { count: withoutPerson })}
                </span>
              </>
            ) : (
              t("results.tile.done_note")
            )
          }
        />
        <StatTile
          label={t("results.tile.needed_label")}
          icon="attention"
          tone={total.waiting > 0 ? "warn" : "neutral"}
          value={total.needed_person}
          note={
            total.waiting > 0 ? (
              <button type="button" className="link-button" onClick={onNeedsYou}>
                {t("results.tile.still_waiting", { count: total.waiting })}
              </button>
            ) : (
              t("results.tile.all_decided")
            )
          }
        />
        <StatTile
          label={t("results.tile.prevented_label")}
          icon="shield"
          tone="neutral"
          value={total.wrong_record_prevented}
          note={t("results.tile.prevented_note")}
        />
        <StatTile
          label={t("results.tile.time_label")}
          icon="half"
          tone="neutral"
          value={
            anyEstimate
              ? t("results.tile.time_about", { duration: formatDuration(savedSeconds) })
              : t("results.tile.time_not_enough")
          }
          note={t("results.tile.time_note")}
        />
      </div>

      {switches.length > 0 && <SwitchSection switches={switches} />}

      <section className="results-section" aria-labelledby="by-task">
        <h2 id="by-task">{t("results.by_workflow")}</h2>
        <div className="table-scroll">
          <table className="results-table">
            <thead>
              <tr>
                <th>{t("results.col.workflow")}</th>
                <th className="num">{t("results.col.done")}</th>
                <th className="num">{t("results.col.needed")}</th>
                <th className="num">{t("results.col.prevented")}</th>
                <th>{t("results.col.minutes")}</th>
                <th className="num">{t("results.col.time_saved")}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.task.key}>
                  <td>{row.task.current.name}</td>
                  <td className="num tnum">
                    {row.counts.done_checked}
                    {(row.counts.saved_without_person ?? 0) > 0 && (
                      <span className="stat-sub">
                        {" "}
                        {t("results.without_person_inline", {
                          count: row.counts.saved_without_person,
                        })}
                      </span>
                    )}
                  </td>
                  <td className="num tnum">{row.counts.needed_person}</td>
                  <td className="num tnum">{row.counts.wrong_record_prevented}</td>
                  <td>
                    <input
                      className="input input-number"
                      type="number"
                      min="0.1"
                      step="0.5"
                      inputMode="decimal"
                      aria-label={t("results.minutes_aria", { name: row.task.current.name })}
                      placeholder={t("results.minutes_placeholder")}
                      value={
                        row.custom
                          ? String(minutes[row.task.key])
                          : row.recorded
                            ? String(Math.round((row.recorded / 60) * 10) / 10)
                            : ""
                      }
                      onChange={(event) => setTaskMinutes(row.task.key, event.target.value)}
                    />
                    <span className="baseline-source">
                      {row.custom
                        ? t("results.baseline_custom")
                        : row.recorded
                          ? t("results.baseline_recorded", { duration: formatDuration(row.recorded) })
                          : t("results.baseline_none")}
                    </span>
                  </td>
                  <td className="num tnum">
                    {row.saved !== null && row.counts.done_checked > 0
                      ? t("results.tile.time_about", { duration: formatDuration(row.saved) })
                      : t("results.none_yet")}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="fine-print">{t("results.time_fine_print")}</p>
      </section>

      <section className="results-section" aria-labelledby="recent">
        <h2 id="recent">{t("results.recent_items")}</h2>
        <ul className={`recent-list${recentTags.some(Boolean) ? " with-tags" : ""}`}>
          {recentItems.map((item, index) => {
            const plain = item.result
              ? plainResult(item.execution_outcome, item.transaction_outcome ?? null, {
                  preActionRefusal: item.result === "did_not_start",
                })
              : null;
            const copy = plain ? resultCopy(plain) : null;
            const closedByPerson =
              item.status === "confirmed_saved" || item.status === "done_by_person";
            const tag = recentTags[index];
            return (
              <li key={item.item_id}>
                <span className="recent-task">{item.task_name}</span>
                <span className="recent-label mono">{item.label || t("results.item_fallback")}</span>
                {copy ? (
                  <Status tone={copy.tone} icon={iconForTone(copy.tone)}>
                    {closedByPerson ? t("results.finished_by_person") : copy.label}
                  </Status>
                ) : (
                  <Status tone="neutral" icon="ring">
                    {t("results.waiting_to_run")}
                  </Status>
                )}
                {recentTags.some(Boolean) &&
                  (tag ? <span className="mode-tag">{tag}</span> : <span />)}
                <span className="recent-time">
                  {relativeTime(item.finished_at || item.created_at)}
                </span>
              </li>
            );
          })}
        </ul>
        <p className="fine-print">
          {t("results.recent_fine_print", { switchLabel: SWITCH_LABEL })}
        </p>
      </section>
    </div>
  );
}

function SwitchSection({ switches }: { switches: SwitchSummary[] }) {
  const { t } = useT();
  function switchDetail(entry: SwitchSummary): string {
    switch (entry.state) {
      case "on":
        return entry.turned_on
          ? t("results.switch.since", { date: shortDate(entry.turned_on.at) })
          : "";
      case "waiting_for_cloud":
        return t("results.switch.waiting_for_cloud");
      case "not_used_here":
        return t("results.switch.not_used_here");
      case "off": {
        const since = entry.off_at
          ? `${t("results.switch.since", { date: shortDate(entry.off_at) })} `
          : "";
        return `${since}${offReasonSentence(entry.off_reason, {
          step: entry.off_step,
          byThisComputer: entry.off_by_this_computer,
        })}`;
      }
      default:
        return "";
    }
  }
  return (
    <section className="results-section" aria-labelledby="switches">
      <h2 id="switches">{SWITCH_LABEL}</h2>
      <ul className="switch-summary">
        {switches.map((entry) => {
          const status = switchStatus(entry.state);
          return (
            <li key={entry.workflow_id}>
              <span className="switch-summary-task">
                {entry.task_name || t("results.switch.fallback_workflow")}
              </span>
              <Status tone={status.tone} icon={status.icon}>
                {status.word}
              </Status>
              <span className="faint">{switchDetail(entry)}</span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
