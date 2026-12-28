// Workflow library — local compiled workflows, their last-run state, halts, and
// sync status. Push to cloud (cloud lane) or open the local teach view (byoc).
import { useEffect, useState } from "react";
import { useT } from "../i18n/context";
import { CMD, engineTry } from "../lib/engine";
import type { Workflow } from "../lib/types";
import {
  Button,
  Card,
  CardHead,
  EmptyState,
  Pill,
  StatePill,
} from "../ui/primitives";

export function WorkflowLibrary({
  onQualify,
  onWatch,
  onTeach,
  onRecord,
}: {
  onQualify: (id: string) => void;
  onWatch: (id: string) => void;
  onTeach: (id: string) => void;
  onRecord: () => void;
}) {
  const { t } = useT();
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [loading, setLoading] = useState(true);

  async function refresh() {
    const list = await engineTry<Workflow[]>(CMD.GET_WORKFLOWS, {}, []);
    setWorkflows(list);
    setLoading(false);
  }

  useEffect(() => {
    void refresh();
  }, []);

  return (
    <div className="content">
      <div className="page-head">
        <div className="titles">
          <h1>{t("workflow_library.title")}</h1>
        </div>
        <Button variant="primary" onClick={onRecord}>
          {t("workflow_library.record_new")}
        </Button>
      </div>

      <Card>
        <CardHead
          title={t("workflow_library.card_title")}
        />
        {loading ? (
          <p className="page-sub">{t("common.loading")}</p>
        ) : workflows.length === 0 ? (
          <EmptyState
            title={t("workflow_library.empty_title")}
            body={t("workflow_library.empty_body")}
            action={
              <Button variant="primary" onClick={onRecord}>
                {t("workflow_library.empty_action")}
              </Button>
            }
          />
        ) : (
          <table>
            <thead>
              <tr>
                <th>{t("workflow_library.col.name")}</th>
                <th className="num">{t("workflow_library.col.steps")}</th>
                <th>{t("workflow_library.col.last_run")}</th>
                <th>{t("workflow_library.col.sync")}</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {workflows.map((w) => {
                // After a stop, the next step is to fix the workflow, not to
                // test it for going live.
                const stopped =
                  w.last_run_state === "halted" || w.last_run_state === "failed";
                const teach = Boolean(w.open_halts) || w.last_run_state === "halted";
                return (
                  <tr key={w.id}>
                    <td>
                      {w.name}
                      {w.open_halts ? (
                        <span style={{ marginLeft: "var(--space-2)" }}>
                          <Pill tone="warn">
                            {t("workflow_library.halt_pill", { count: w.open_halts })}
                          </Pill>
                        </span>
                      ) : null}
                    </td>
                    <td className="num">{w.steps}</td>
                    <td>
                      {w.last_run_state ? (
                        <StatePill state={w.last_run_state} />
                      ) : (
                        <span className="page-sub">—</span>
                      )}
                    </td>
                    <td>
                      <Pill tone={w.synced ? "ok" : "neutral"}>
                        {w.synced ? t("workflow_library.synced") : t("workflow_library.local")}
                      </Pill>
                    </td>
                    <td className="num">
                      <div className="row" style={{ justifyContent: "flex-end" }}>
                        {!stopped && (
                          <Button size="sm" onClick={() => onQualify(w.id)}>
                            {t("workflow_library.qualify")}
                          </Button>
                        )}
                        <Button size="sm" onClick={() => onWatch(w.id)}>
                          {t("workflow_library.watch_run")}
                        </Button>
                        {teach ? (
                          <Button size="sm" onClick={() => onTeach(w.id)}>
                            {t("workflow_library.teach_fix")}
                          </Button>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </Card>
    </div>
  );
}
