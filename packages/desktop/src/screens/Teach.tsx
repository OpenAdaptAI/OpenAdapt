// Local teach-the-fix (spec §2, byoc-required). The halted run + a fix
// (re-recorded or corrected) go to the engine's `teach_fix`, which runs
// `openadapt-flow teach` LOCALLY and promotes a new bundle if gated. Teaching
// sends nothing to Cloud; this is the regulated-lane correction surface.
import { useEffect, useState } from "react";
import { useT } from "../i18n/context";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import type { RunPersistenceRetryResponse, RunReport } from "../lib/types";
import { Button, Card, CardHead, Callout, Field, SegControl } from "../ui/primitives";

interface TeachCorrection {
  schema: "openadapt.desktop-teach-correction/v1";
  capture_id: string;
  fix_path: string;
  workflow_id: string;
  run_id: string;
}

interface TeachRecordingResult {
  capture_id?: string | null;
  correction?: TeachCorrection;
}

interface BranchOffer {
  examples: number;
  step_key: string;
}

export function Teach({
  workflowId,
  onDone,
}: {
  workflowId: string;
  onDone: () => void;
}) {
  const { t } = useT();
  const [report, setReport] = useState<RunReport | null>(null);
  const [note, setNote] = useState("");
  const [mode, setMode] = useState<"record" | "describe">("record");
  const [phase, setPhase] = useState<"idle" | "recording" | "teaching">("idle");
  const [result, setResult] = useState<string | null>(null);
  const [retryingPersistence, setRetryingPersistence] = useState(false);
  const [correction, setCorrection] = useState<TeachCorrection | null>(null);
  const [branchOffer, setBranchOffer] = useState<BranchOffer | null>(null);
  const [branching, setBranching] = useState(false);

  useEffect(() => {
    engineTry<RunReport | null>(
      CMD.GET_RUN_REPORT,
      { workflow_id: workflowId },
      null,
    ).then(setReport);
  }, [workflowId]);

  async function recordFix() {
    if (!report?.run_id) {
      setResult(t("teach.open_halted_record"));
      return;
    }
    setPhase("recording");
    setResult(null);
    setCorrection(null);
    try {
      await engineInvoke(CMD.START_RECORDING, {
        purpose: "teach_fix",
        workflow_id: workflowId,
        run_id: report.run_id,
      });
    } catch (error) {
      setResult(String(error));
      setPhase("idle");
    }
  }
  async function stopFix() {
    try {
      const stopped = await engineInvoke<TeachRecordingResult>(
        CMD.STOP_RECORDING,
        {},
      );
      if (stopped.correction) {
        setCorrection(stopped.correction);
        setResult(t("teach.correction_recorded"));
      } else {
        setResult(t("teach.bind_failed"));
      }
    } catch (error) {
      setResult(String(error));
    } finally {
      setPhase("idle");
    }
  }

  async function teach() {
    if (!report?.run_id) {
      setResult(t("teach.open_halted_submit"));
      return;
    }
    setPhase("teaching");
    setResult(null);
    try {
      const r = await engineInvoke<{
        promoted?: boolean;
        message?: string;
        branch_offer?: BranchOffer;
      }>(
        CMD.TEACH_FIX,
        {
          workflow_id: workflowId,
          run_id: report.run_id,
          note,
          mode,
          fix_capture_id: correction?.capture_id,
          fix_path: correction?.fix_path,
        },
      );
      setResult(
        r?.promoted
          ? t("teach.promoted")
          : r?.message ?? t("teach.submitted"),
      );
      setBranchOffer(r?.branch_offer ?? null);
    } catch (e) {
      setResult(String(e));
    } finally {
      setPhase("idle");
    }
  }

  async function teachBranch() {
    if (!branchOffer) return;
    setBranching(true);
    try {
      const r = await engineInvoke<{ ok?: boolean; message?: string }>(
        CMD.TEACH_BRANCH,
        { workflow_id: workflowId, step_key: branchOffer.step_key },
      );
      setResult(r?.message ?? t("teach.branch_sent"));
      if (r?.ok) setBranchOffer(null);
    } catch (e) {
      setResult(String(e));
    } finally {
      setBranching(false);
    }
  }

  async function retryPersistence() {
    if (!report) return;
    setRetryingPersistence(true);
    setResult(null);
    try {
      const response = await engineInvoke<RunPersistenceRetryResponse>(
        CMD.RETRY_RUN_PERSISTENCE,
        { workflow_id: workflowId, run_id: report.run_id },
      );
      if (response.ok && response.report) {
        setReport(response.report);
        setResult(t("teach.persistence_saved"));
      } else {
        setResult(response.error || t("teach.persistence_failed"));
      }
    } catch {
      setResult(t("teach.persistence_failed"));
    } finally {
      setRetryingPersistence(false);
    }
  }

  return (
    <div className="content">
      <div className="page-head">
        <div className="titles">
          <h1>{t("teach.title")}</h1>
        </div>
      </div>

      {report?.halt && (
        <Card>
          <CardHead eyebrow={t("teach.halted_step")} title={report.halt.step_intent} />
          <Callout tone="warn">{report.halt.reason}</Callout>
        </Card>
      )}

      {report?.persistence && report.persistence.state !== "persisted" && (
        <Card>
          <CardHead
            title={t("teach.save_before_title")}
            sub={report.persistence.message}
          />
          {report.persistence.retryable && (
            <Button
              disabled={retryingPersistence}
              onClick={() => void retryPersistence()}
            >
              {retryingPersistence ? t("teach.saving") : t("teach.retry_save")}
            </Button>
          )}
        </Card>
      )}

      <Card>
        <CardHead
          title={t("teach.show_title")}
          sub={t("teach.show_sub")}
        />

        <div className="teach-mode-bar">
          <SegControl<"record" | "describe">
            value={mode}
            onChange={setMode}
            options={[
              { value: "record", label: t("teach.mode_record") },
              { value: "describe", label: t("teach.mode_describe") },
            ]}
          />
        </div>

        <div className="teach-bench">
          {mode === "record" ? (
            <div className="row">
              {phase === "recording" ? (
                <>
                  <span className="rec-dot" />
                  <Button variant="danger" onClick={stopFix}>
                    {t("teach.stop_fix_recording")}
                  </Button>
                </>
              ) : (
                <>
                  <Button variant="ghost" onClick={recordFix}>
                    {t("teach.record_correct")}
                  </Button>
                  <span className="page-sub">{t("teach.record_note")}</span>
                </>
              )}
            </div>
          ) : (
            <Field
              label={t("teach.describe_label")}
              hint={t("teach.describe_hint")}
            >
              <textarea
                className="input"
                value={note}
                onChange={(e) => setNote(e.target.value)}
              />
            </Field>
          )}
        </div>

        <div className="teach-footer">
          <Button variant="ghost" onClick={onDone}>
            {t("teach.back_library")}
          </Button>
          <Button
            variant="primary"
            disabled={
              phase !== "idle" ||
              (mode === "record" && correction === null) ||
              (mode === "describe" && note.trim() === "")
            }
            onClick={teach}
          >
            {phase === "teaching" ? t("teach.teaching") : t("teach.submit_fix")}
          </Button>
        </div>

        {result && (
          <div style={{ marginTop: "var(--space-4)" }}>
            <Callout tone="info">{result}</Callout>
          </div>
        )}
      </Card>

      {branchOffer && (
        <Card>
          <CardHead
            title={t("teach.branch_title", { count: branchOffer.examples })}
            sub={t("teach.branch_sub")}
          />
          <div className="row">
            <Button
              variant="primary"
              disabled={branching}
              onClick={() => void teachBranch()}
            >
              {branching ? t("teach.branch_learning") : t("teach.branch_button")}
            </Button>
            <Button variant="ghost" onClick={() => setBranchOffer(null)}>
              {t("common.not_now")}
            </Button>
          </div>
        </Card>
      )}
    </div>
  );
}
