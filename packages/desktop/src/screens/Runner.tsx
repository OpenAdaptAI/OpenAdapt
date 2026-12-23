// Hosted runner status, operator control, and recent terminal outcomes.
import { useEffect, useState } from "react";
import { useT } from "../i18n/context";
import { CMD, EVT, engineInvoke, engineTry, onEngineEvent } from "../lib/engine";
import { plainResultForTransaction, resultCopy } from "../lib/outcomes";
import type { RunnerRun, RunnerStatus } from "../lib/types";
import {
  Button,
  Callout,
  Card,
  CardHead,
  EmptyState,
  Pill,
  StatusDot,
} from "../ui/primitives";

const EMPTY: RunnerStatus = { enabled: false, state: "disabled", last_runs: [] };

function stateTone(state: RunnerStatus["state"]): "ok" | "warn" | "off" | "run" {
  switch (state) {
    case "polling":
      return "ok";
    case "running":
      return "run";
    case "reauth_required":
    case "incompatible":
    case "error":
      return "warn";
    default:
      return "off";
  }
}

function stateLabelKey(state: RunnerStatus["state"]): string {
  switch (state) {
    case "polling":
      return "runner.state.polling";
    case "running":
      return "runner.state.running";
    case "stopping":
      return "runner.state.stopping";
    case "reauth_required":
      return "runner.state.reauth_required";
    case "incompatible":
      return "runner.state.incompatible";
    case "error":
      return "runner.state.error";
    case "offline":
      return "runner.state.offline";
    default:
      return "runner.state.disabled";
  }
}

// Cloud runs carry Flow's transaction outcome. The plain label derives from
// it, so only a proven no-effect stop can read as "Stopped before saving".
function outcomeView(outcome: string | null | undefined, inProgressLabel: string): {
  label: string;
  tone: "ok" | "warn" | "neutral" | "crit";
} {
  if (!outcome) return { label: inProgressLabel, tone: "neutral" };
  const copy = resultCopy(plainResultForTransaction(outcome));
  return {
    label: copy.label,
    tone: copy.tone === "crit" ? "crit" : copy.tone,
  };
}

export function Runner() {
  const { t } = useT();
  const [status, setStatus] = useState<RunnerStatus>(EMPTY);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    engineTry<RunnerStatus>(CMD.RUNNER_STATUS, {}, EMPTY).then(setStatus);
    const unsub = onEngineEvent<RunnerStatus>(EVT.RUNNER_STATE, setStatus);
    return () => {
      unsub.then((u) => u()).catch(() => {});
    };
  }, []);

  async function toggle() {
    setBusy(true);
    try {
      const next = await engineInvoke<RunnerStatus>(
        status.enabled ? CMD.RUNNER_DISABLE : CMD.RUNNER_ENABLE,
        {},
      );
      setStatus(next);
    } catch {
      /* engine offline: leave state as-is */
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="content">
      <div className="page-head">
        <div className="titles">
          <h1>{t("runner.title")}</h1>
        </div>
      </div>

      <Callout tone="info" title={t("runner.how_title")}>
        {t("runner.how_body")}
      </Callout>

      <Card>
        <CardHead
          title={t("runner.this_computer")}
          sub={t("runner.this_computer_sub")}
        />
        <div className="row">
          <StatusDot tone={stateTone(status.state)} />
          <span>{t(stateLabelKey(status.state))}</span>
          {status.runner_id && (
            <span className="page-sub mono">{status.runner_id}</span>
          )}
          <span className="spacer" />
          <Button onClick={toggle} disabled={busy || status.state === "stopping"}>
            {status.enabled ? t("runner.stop_button") : t("runner.accept_button")}
          </Button>
        </div>
        {status.state === "reauth_required" && (
          <Callout tone="warn" title={t("runner.state.reauth_required")}>
            {t("runner.reauth_body")}
          </Callout>
        )}
        {status.state === "incompatible" && (
          <Callout tone="warn" title={t("runner.state.incompatible")}>
            {t("runner.incompatible_body")}
          </Callout>
        )}
        {status.last_error &&
          status.state !== "reauth_required" &&
          status.state !== "incompatible" && (
            <p className="page-sub">{status.last_error}</p>
          )}
      </Card>

      <Card>
        <CardHead
          title={t("runner.last_runs_title")}
          sub={t("runner.last_runs_sub")}
        />
        {status.last_runs.length === 0 ? (
          <EmptyState
            title={t("runner.empty_title")}
            body={t("runner.empty_body")}
          />
        ) : (
          <div className="list">
            {status.last_runs.map((run: RunnerRun) => {
              const view = outcomeView(run.outcome, t("runner.in_progress"));
              return (
                <div className="row" key={run.run_id}>
                  <span className="mono">{run.run_id}</span>
                  <span title={run.outcome ?? run.phase ?? "pending"}>
                    <Pill tone={view.tone}>
                      {run.outcome ? view.label : (run.phase ?? t("runner.in_progress"))}
                    </Pill>
                  </span>
                  {run.updated_at && (
                    <span className="page-sub">
                      {new Date(run.updated_at).toLocaleString()}
                    </span>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </Card>
    </div>
  );
}
