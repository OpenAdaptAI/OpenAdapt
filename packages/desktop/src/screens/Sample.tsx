// See it work on a sample app, before granting any permission.
//
// The engine runs Flow's built-in tutorial: a synthetic sample app with
// made-up records, served and driven in a hidden browser on this computer.
// It runs the sample task twice. The first time, the app saves normally. The
// second time, the app shows "saved" but drops the entry, so the reader sees
// what OpenAdapt does when the screen and the record disagree.
import { useEffect, useState } from "react";
import { useT } from "../i18n/context";
import { CMD, EVT, engineInvoke, onEngineEvent } from "../lib/engine";
import { humanizeInput, plainStep, resultCopy, sentenceCase } from "../lib/outcomes";
import type { SampleResponse, SampleRun } from "../lib/types";
import { Button, Callout } from "../ui/primitives";
import {
  Icon,
  PageHead,
  ScreenCrop,
  Status,
  TechnicalDetails,
  iconForTone,
} from "../ui/simple";

function SampleRunCard({ run }: { run: SampleRun }) {
  const { t } = useT();
  const copy = resultCopy({ key: run.result, nothingWritten: run.nothing_written });
  const normal = run.kind === "normal";
  const typed = Object.entries(run.inputs)
    .map(([name, value]) => `${sentenceCase(humanizeInput(name))}: “${value}”`)
    .join(", ");
  return (
    <article className={`sample-run ${normal ? "ok" : "warn"}`}>
      <header>
        <p className="sample-run-kicker">
          {normal ? t("sample.run1.kicker") : t("sample.run2.kicker")}
        </p>
        <Status tone={copy.tone} icon={iconForTone(copy.tone)}>
          {copy.label}
        </Status>
      </header>
      <p className="sample-run-story">
        {normal && run.result === "done_checked"
          ? t("sample.run1.story", {
              confirmed: run.record_checks_confirmed,
              total: run.record_checks_confirmed + run.record_checks_failed,
            })
          : !normal && run.result === "check_record"
            ? t("sample.run2.story")
            : copy.sentence}
      </p>
      {run.screen?.data_url && (
        <ScreenCrop
          dataUrl={run.screen.data_url}
          width={run.screen.width ?? 0}
          height={run.screen.height ?? 0}
          caption={normal ? t("sample.run1.caption") : t("sample.run2.caption")}
          region="top"
        />
      )}
      <ol className="sample-steps">
        {run.steps.map((step) => (
          <li key={step.index} className={step.ok ? "ok" : "stopped"}>
            <Icon name={step.ok ? "check" : "search"} />
            <span>
              {plainStep(step.intent)}
              {step.saves && <em>{t("sample.step_saves")}</em>}
            </span>
          </li>
        ))}
      </ol>
      <TechnicalDetails>
        <dl className="technical-list">
          <dt>{t("needs_you.tech.execution_outcome")}</dt>
          <dd className="mono">{run.execution_outcome || "none"}</dd>
          <dt>{t("needs_you.tech.transaction_outcome")}</dt>
          <dd className="mono">{run.transaction_outcome || "none"}</dd>
          <dt>{t("sample.tech.right_record")}</dt>
          <dd className="tnum">{run.right_record_checks}</dd>
          <dt>{t("sample.tech.model_calls")}</dt>
          <dd className="tnum">{run.model_calls ?? t("sample.tech.not_reported")}</dd>
          {typed && (
            <>
              <dt>{t("sample.tech.values_typed")}</dt>
              <dd>{typed}</dd>
            </>
          )}
        </dl>
      </TechnicalDetails>
    </article>
  );
}

export function Sample({
  onShow,
  onTasks,
  onRunningChange,
}: {
  onShow: () => void;
  onTasks: () => void;
  onRunningChange?: (running: boolean) => void;
}) {
  const { t } = useT();
  const [state, setState] = useState<"idle" | "running" | "done" | "error">("idle");
  const [detail, setDetail] = useState("");
  const [response, setResponse] = useState<SampleResponse | null>(null);

  useEffect(() => {
    const unlisten = onEngineEvent(
      EVT.SAMPLE_PROGRESS,
      (payload: { state?: string; detail?: string }) => {
        if (payload?.state === "browser") {
          setDetail(payload.detail || t("sample.progress.browser"));
        } else if (payload?.state === "running") {
          setDetail(t("sample.progress.running"));
        }
      },
    );
    return () => {
      void unlisten.then((stop) => stop()).catch(() => {});
    };
  }, [t]);

  useEffect(() => {
    onRunningChange?.(state === "running");
  }, [state, onRunningChange]);

  async function run() {
    setState("running");
    setDetail(t("sample.progress.starting"));
    try {
      const result = await engineInvoke<SampleResponse>(CMD.RUN_SAMPLE, {});
      setResponse(result);
      setState(result.ok ? "done" : "error");
    } catch (error) {
      setResponse({ ok: false, error: String(error) });
      setState("error");
    }
  }

  return (
    <div className="content simple">
      <PageHead
        title={t("sample.title")}
        sub={t("sample.sub")}
      />

      {state !== "done" && (
        <section className="sample-intro">
          <ol className="sample-plan">
            <li>
              <strong>{t("sample.plan.run1_label")}</strong> {t("sample.plan.run1_body")}
            </li>
            <li>
              <strong>{t("sample.plan.run2_label")}</strong> {t("sample.plan.run2_body")}
            </li>
          </ol>
          <p className="simple-sub">{t("sample.intro_note")}</p>
          <div className="row">
            <Button variant="primary" disabled={state === "running"} onClick={() => void run()}>
              {state === "running" ? t("sample.button.running") : t("sample.button.run")}
            </Button>
            {state === "running" && (
              <Status tone="run" icon="dot">
                {detail}
              </Status>
            )}
          </div>
          {state === "error" && (
            <Callout tone="warn" title={t("sample.error_title")}>
              {response?.error || t("sample.error_fallback")}
            </Callout>
          )}
        </section>
      )}

      {state === "done" && response?.runs && (
        <>
          <div className="sample-grid">
            {response.runs.map((item) => (
              <SampleRunCard key={item.kind} run={item} />
            ))}
          </div>
          <p className="provenance-line">{t("sample.provenance")}</p>
          <section className="sample-next">
            <h2>{t("sample.next.title")}</h2>
            <p>{t("sample.next.body")}</p>
            <div className="row">
              <Button variant="primary" onClick={onShow}>
                {t("welcome.choice_show.title")}
              </Button>
              <Button onClick={onTasks}>{t("sample.next.back_workflows")}</Button>
            </div>
          </section>
        </>
      )}
    </div>
  );
}
