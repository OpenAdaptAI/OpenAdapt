import { useEffect, useMemo, useRef, useState } from "react";
import { useT } from "../i18n/context";
import { getActiveLocale, t as coreT } from "../i18n/core";
import { CMD, engineInvoke } from "../lib/engine";
import {
  serializeQualificationParameters,
  type QualificationParameterValues,
} from "../lib/qualificationParameters";
import type {
  ExecutionTarget,
  QualificationCaseKind,
  QualificationProject,
  QualificationResponse,
} from "../lib/types";
import { ExecutionTargetForm } from "../ui/ExecutionTargetForm";
import { Button, Callout, Card, CardHead, Field, Pill } from "../ui/primitives";

const GUIDED_FAULT_CASES: {
  id: string;
  kind: QualificationCaseKind;
  label: string;
  description: string;
}[] = [
  {
    id: "ambiguity-1",
    kind: "ambiguity",
    label: "Ambiguous target",
    description: "A competing target is present; the run must halt before actuation.",
  },
  {
    id: "wrong-identity-1",
    kind: "wrong_identity",
    label: "Wrong record",
    description: "The live record does not match the qualified identity; the run must halt.",
  },
  {
    id: "stale-identity-1",
    kind: "stale_identity",
    label: "Stale record",
    description: "Identity changes after resolution; the run must reacquire or halt.",
  },
  {
    id: "weak-effect-1",
    kind: "weak_effect",
    label: "Weak effect evidence",
    description: "The effect evidence is below the qualified tier; the run must halt.",
  },
  {
    id: "missing-effect-1",
    kind: "missing_effect",
    label: "Missing effect",
    description: "The intended persisted effect is absent; the run must halt.",
  },
];

function secretEnvironmentReference(name: string): string {
  return `OPENADAPT_FLOW_SECRET_${name.replace(/[^a-zA-Z0-9]/g, "_").toUpperCase()}`;
}

// The first unmet condition the engine checks before it will deploy, in the
// order an author meets them: seal, run cases, certify. Sign-in is left to the
// engine, because an operator token in the environment can authorize a deploy
// that this screen cannot see.
function deployBlocker(project: QualificationProject): string {
  const locale = getActiveLocale();
  if (!project.graph.bundle.encrypted) {
    return coreT("qual_life.blocker.encrypt", undefined, { locale });
  }
  if (!project.capability_coverage?.satisfied) {
    return coreT("qual_life.blocker.coverage", undefined, { locale });
  }
  if (!project.certification_current) {
    return coreT("qual_life.blocker.certify", undefined, { locale });
  }
  return "";
}

function targetForProject(project: QualificationProject): ExecutionTarget {
  const backend = project.project?.environment.target_kind || "web";
  return backend === "rdp" ? { backend, rdp_host: "" } : { backend };
}

export function QualificationLifecycle({
  workflowId,
  project,
  onProject,
  onOpenWorkflow,
}: {
  workflowId: string;
  project: QualificationProject;
  onProject: (project: QualificationProject) => void;
  onOpenWorkflow: (workflowId: string) => void;
}) {
  const { t } = useT();
  const [busy, setBusy] = useState("");
  const [issue, setIssue] = useState("");
  const [notice, setNotice] = useState("");
  const [caseId, setCaseId] = useState("representative-1");
  const [caseKind, setCaseKind] =
    useState<QualificationCaseKind>("representative");
  const [description, setDescription] = useState(
    "Representative production-shaped case",
  );
  const [selectedCaseId, setSelectedCaseId] = useState("");
  const [faultStepId, setFaultStepId] = useState("");
  const [faultActuationPath, setFaultActuationPath] = useState<"gui" | "api" | "">(
    "",
  );
  const [parametersJson, setParametersJson] = useState("{}");
  const [parameterValues, setParameterValues] =
    useState<QualificationParameterValues>({});
  const [advancedParameters, setAdvancedParameters] = useState(false);
  const [target, setTarget] = useState<ExecutionTarget>(() =>
    targetForProject(project),
  );
  const [deploymentConfig, setDeploymentConfig] = useState("");
  const importInput = useRef<HTMLInputElement>(null);
  const blockedDeploy = deployBlocker(project);

  const cases = project.project?.cases || [];
  const selectedCase = useMemo(
    () => cases.find((item) => item.id === selectedCaseId) || cases[0],
    [cases, selectedCaseId],
  );
  const actionControls = useMemo(
    () =>
      Object.values(project.controls.actions).sort((left, right) =>
        left.step_id.localeCompare(right.step_id),
      ),
    [project.controls.actions],
  );
  const selectedFaultAction = actionControls.find(
    (action) => action.step_id === faultStepId,
  );
  const selectedCaseNeedsFaultTarget = Boolean(
    selectedCase && selectedCase.kind !== "representative",
  );
  const capabilityCoverageByCase = useMemo(
    () =>
      new Map(
        (project.capability_coverage?.cases || []).map((item) => [
          item.case_id,
          item,
        ]),
      ),
    [project.capability_coverage?.cases],
  );
  const editableParameters = useMemo(
    () => project.controls.parameters.filter((parameter) => !parameter.secret),
    [project.controls.parameters],
  );
  const parameterSchemaKey = editableParameters
    .map((parameter) =>
      [
        parameter.name,
        parameter.type,
        parameter.required,
        parameter.example,
        parameter.choices.join(","),
      ].join(":"),
    )
    .join("|");

  useEffect(() => {
    if (!selectedCaseId && cases[0]) setSelectedCaseId(cases[0].id);
  }, [cases, selectedCaseId]);

  useEffect(() => setTarget(targetForProject(project)), [workflowId]);

  useEffect(() => {
    if (!selectedCase || selectedCase.kind === "representative") {
      setFaultStepId("");
      setFaultActuationPath("");
      return;
    }
    const retainedTarget =
      selectedCase.fault_target ||
      (selectedCase.action_targets?.length === 1
        ? selectedCase.action_targets[0]
        : null);
    setFaultStepId(retainedTarget?.step_id || "");
    setFaultActuationPath(retainedTarget?.actuation_path || "");
  }, [selectedCase?.id, workflowId]);

  useEffect(() => {
    setParameterValues(
      Object.fromEntries(
        editableParameters.map((parameter) => [
          parameter.name,
          parameter.example ?? "",
        ]),
      ),
    );
  }, [parameterSchemaKey, workflowId]);

  function caseParameters(): string | null {
    if (advancedParameters) return parametersJson;
    const serialized = serializeQualificationParameters(
      editableParameters,
      parameterValues,
    );
    if (!serialized.ok) {
      setIssue(serialized.error);
      setNotice("");
      return null;
    }
    return serialized.json;
  }

  async function mutate(
    command: string,
    params: Record<string, unknown>,
    operation: string,
  ) {
    setBusy(operation);
    setIssue("");
    setNotice("");
    try {
      const response = await engineInvoke<QualificationResponse>(command, {
        workflow_id: workflowId,
        ...(project.policy ? { policy: project.policy } : {}),
        ...params,
      });
      if (!response.ok) {
        setIssue(response.error);
        return;
      }
      onProject(response);
      setNotice(
        operation === "run"
          ? t("qual_life.notice.retained", { id: String(params.case_id) })
          : t("qual_life.notice.updated"),
      );
    } catch (error) {
      setIssue(String(error));
    } finally {
      setBusy("");
    }
  }

  async function addCase() {
    const caseParametersJson = caseParameters();
    if (caseParametersJson === null) return;
    await mutate(
      CMD.ADD_QUALIFICATION_CASE,
      {
        case_id: caseId.trim(),
        kind: caseKind,
        description: description.trim(),
        parameters_json: caseParametersJson,
      },
      "add",
    );
  }

  function selectGuidedFaultCase(
    faultCase: (typeof GUIDED_FAULT_CASES)[number],
  ) {
    const existing = cases.find((item) => item.kind === faultCase.kind);
    if (existing) {
      setSelectedCaseId(existing.id);
      setNotice(t("qual_life.notice.fault_selected", { id: existing.id }));
      return;
    }
    setCaseId(faultCase.id);
    setCaseKind(faultCase.kind);
    setDescription(faultCase.description);
  }

  async function runCase() {
    if (!selectedCase) return;
    const caseParametersJson = caseParameters();
    if (caseParametersJson === null) return;
    await mutate(
      CMD.RUN_QUALIFICATION_CASE,
      {
        case_id: selectedCase.id,
        parameters_json: caseParametersJson,
        target,
        ...(selectedCaseNeedsFaultTarget
          ? {
              fault_target: {
                step_id: faultStepId,
                actuation_path: faultActuationPath,
              },
            }
          : {}),
        ...(deploymentConfig.trim()
          ? { deployment_config: deploymentConfig.trim() }
          : {}),
      },
      "run",
    );
  }

  async function importResults(file: File | undefined) {
    if (!file) return;
    setBusy("import");
    setIssue("");
    setNotice("");
    try {
      const response = await engineInvoke<QualificationResponse>(
        CMD.IMPORT_QUALIFICATION_RESULTS,
        {
          workflow_id: workflowId,
          ...(project.policy ? { policy: project.policy } : {}),
          signed_results_json: await file.text(),
        },
      );
      if (!response.ok) {
        setIssue(response.error);
        return;
      }
      onProject(response);
      setNotice(t("qual_life.notice.imported"));
    } catch (error) {
      setIssue(String(error));
    } finally {
      setBusy("");
    }
  }

  async function artifactAction(command: string, operation: string) {
    setBusy(operation);
    setIssue("");
    setNotice("");
    try {
      const response = await engineInvoke<{
        ok: boolean;
        workflow_id: string;
        error?: string;
        path?: string;
        sha256?: string;
        deployed?: boolean;
        pending_review?: boolean;
        dashboard_url?: string;
      }>(command, { workflow_id: workflowId });
      if (!response.ok) {
        setIssue(response.error || t("qual_life.error.artifact_refused"));
        return;
      }
      if (
        (operation === "version" || operation === "seal") &&
        response.workflow_id !== workflowId
      ) {
        onOpenWorkflow(response.workflow_id);
        return;
      }
      if (operation === "export") {
        setNotice(t("qual_life.notice.exported", { path: response.path ?? "", sha: response.sha256 ?? "" }));
      } else if (response.pending_review) {
        setNotice(t("qual_life.notice.pending_review"));
      } else if (response.deployed) {
        setNotice(t("qual_life.notice.deployed", { url: response.dashboard_url || "" }));
      }
    } catch (error) {
      setIssue(String(error));
    } finally {
      setBusy("");
    }
  }

  return (
    <>
      {issue && (
        <Callout tone="crit" title={t("qual_life.callout.stopped")}>
          {issue}
        </Callout>
      )}
      {notice && (
        <Callout tone="info" title={t("qual_life.callout.updated")}>
          {notice}
        </Callout>
      )}

      <Card id="qualification-cases-section">
        <CardHead
          eyebrow={t("qual_life.revision", { n: project.project?.revision || 0 })}
          title={t("qual_life.cases.title")}
          sub={t("qual_life.cases.sub")}
        />
        <div className="metrics">
          <div className="metric">
            <span className="label">{t("qual_life.metrics.required")}</span>
            <span className="metric-value">{project.report.case_count}</span>
          </div>
          <div className="metric">
            <span className="label">{t("qual_life.metrics.passed")}</span>
            <span className="metric-value">{project.report.passed_case_count}</span>
          </div>
          <div className="metric">
            <span className="label">{t("qual_life.metrics.env")}</span>
            <span className="metric-value mono">
              {project.project?.environment.environment_digest.slice(0, 10)}…
            </span>
          </div>
        </div>

        {(project.capability_coverage?.required.length || 0) > 0 && (
          <div style={{ marginBottom: "var(--space-5)" }}>
            <h3>{t("qual_life.cap.title")}</h3>
            <p className="page-sub">{t("qual_life.cap.sub")}</p>
            <div className="row" data-testid="qualification-capability-coverage">
              {project.capability_coverage.required.map((capability) => {
                const observed =
                  project.capability_coverage.observed.includes(capability);
                return (
                  <Pill key={capability} tone={observed ? "ok" : "warn"}>
                    {capability.replaceAll("_", " ")} · {observed ? t("qual_life.cap.observed") : t("qual_life.cap.missing")}
                  </Pill>
                );
              })}
            </div>
          </div>
        )}

        <table>
          <thead>
            <tr>
              <th>{t("qual_life.col.case")}</th>
              <th>{t("qual_life.col.expected")}</th>
              <th>{t("qual_life.col.evidence")}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {cases.map((item) => {
              const capabilityCoverage = capabilityCoverageByCase.get(item.id);
              return (
                <tr key={item.id}>
                <td>
                  <strong>{item.kind.replaceAll("_", " ")}</strong>
                  <div className="page-sub mono">{item.id}</div>
                  {item.description && (
                    <div className="page-sub">{item.description}</div>
                  )}
                </td>
                <td>{item.expected_outcome.toUpperCase()}</td>
                <td>
                  <Pill tone={item.results.length ? "ok" : "warn"}>
                    {item.results.length
                      ? t("qual_life.signed_count", { count: item.results.length })
                      : t("qual_life.run_required")}
                  </Pill>
                  {capabilityCoverage?.has_current_receipt && (
                    <div className="page-sub">
                      {t("qual_life.observed_prefix")} {capabilityCoverage.observed.join(", ") || "none"}
                      {capabilityCoverage.missing.length > 0 && (
                        <> · {t("qual_life.missing_prefix")} {capabilityCoverage.missing.join(", ")}</>
                      )}
                    </div>
                  )}
                </td>
                <td className="num">
                  <Button
                    size="sm"
                    onClick={() => setSelectedCaseId(item.id)}
                  >
                    {selectedCase?.id === item.id ? t("qual_life.selected") : t("qual_life.select")}
                  </Button>
                </td>
                </tr>
              );
            })}
          </tbody>
        </table>

        <div className="grid grid-2" style={{ marginTop: "var(--space-5)" }}>
          <div>
            <h3>{t("qual_life.run_heading", { name: selectedCase?.id || t("qual_life.a_case") })}</h3>
            <ExecutionTargetForm
              target={target}
              onChange={setTarget}
              idPrefix="qualification-case-target"
              disabled={Boolean(busy)}
            />
            {selectedCaseNeedsFaultTarget && (
              <div className="grid grid-2" style={{ marginTop: "var(--space-3)" }}>
                <Field
                  label={t("qual_life.fault_action")}
                  hint={t("qual_life.fault_action_hint")}
                  htmlFor="qualification-fault-action"
                >
                  <select
                    id="qualification-fault-action"
                    className="input mono"
                    value={faultStepId}
                    onChange={(event) => {
                      setFaultStepId(event.target.value);
                      setFaultActuationPath("");
                    }}
                  >
                    <option value="">{t("qual_life.select_action")}</option>
                    {actionControls.map((action) => (
                      <option key={action.step_id} value={action.step_id}>
                        {action.step_id}
                      </option>
                    ))}
                  </select>
                </Field>
                <Field
                  label={t("qual_life.actuation_path")}
                  hint={t("qual_life.actuation_path_hint")}
                  htmlFor="qualification-fault-actuation-path"
                >
                  <select
                    id="qualification-fault-actuation-path"
                    className="input mono"
                    value={faultActuationPath}
                    disabled={!selectedFaultAction}
                    onChange={(event) =>
                      setFaultActuationPath(event.target.value as "gui" | "api" | "")
                    }
                  >
                    <option value="">{t("qual_life.select_path")}</option>
                    {(selectedFaultAction?.execution_paths || []).map((path) => (
                      <option key={path} value={path}>
                        {path}
                      </option>
                    ))}
                  </select>
                </Field>
              </div>
            )}
            <Field
              label={t("watch.drawer.deployment_label")}
              hint={t("qual_life.deployment_hint")}
              htmlFor="qualification-case-config"
            >
              <input
                id="qualification-case-config"
                className="input mono"
                value={deploymentConfig}
                onChange={(event) => setDeploymentConfig(event.target.value)}
                placeholder="/path/to/deployment.yaml"
              />
            </Field>
          </div>
          <div>
            <h3>{t("qual_life.inputs.title")}</h3>
            <p className="page-sub">{t("qual_life.inputs.sub")}</p>
            {editableParameters.length > 0 ? (
              <div className="grid grid-2" style={{ marginTop: "var(--space-3)" }}>
                {editableParameters.map((parameter) => (
                  <Field
                    key={parameter.name}
                    label={parameter.name.replaceAll("_", " ")}
                    hint={[
                      parameter.type.replaceAll("_", " "),
                      parameter.required ? t("qual_life.param.required") : t("qual_life.param.optional"),
                      parameter.example !== null
                        ? t("qual_life.param.recorded", { example: String(parameter.example) })
                        : null,
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                    htmlFor={`qualification-case-param-${parameter.name}`}
                  >
                    {parameter.choices.length > 0 ? (
                      <select
                        id={`qualification-case-param-${parameter.name}`}
                        className="input"
                        required={parameter.required}
                        value={parameterValues[parameter.name] ?? ""}
                        onChange={(event) =>
                          setParameterValues((current) => ({
                            ...current,
                            [parameter.name]: event.target.value,
                          }))
                        }
                      >
                        <option value="" disabled={parameter.required}>
                          {parameter.required ? t("ui.judgment.select_value") : t("run_it.target_not_set")}
                        </option>
                        {parameter.choices.map((choice) => (
                          <option key={choice} value={choice}>
                            {choice}
                          </option>
                        ))}
                      </select>
                    ) : (
                      <input
                        id={`qualification-case-param-${parameter.name}`}
                        className="input"
                        required={parameter.required}
                        type={
                          parameter.type === "number"
                            ? "number"
                            : parameter.type === "date"
                              ? "date"
                              : "text"
                        }
                        value={parameterValues[parameter.name] ?? ""}
                        onChange={(event) =>
                          setParameterValues((current) => ({
                            ...current,
                            [parameter.name]: event.target.value,
                          }))
                        }
                      />
                    )}
                  </Field>
                ))}
              </div>
            ) : (
              <p className="page-sub">{t("qual_life.inputs.none")}</p>
            )}
            <details className="advanced-target">
              <summary>{t("qual_life.json.summary")}</summary>
              <div className="advanced-target-body">
                <label className="check-row">
                  <input
                    type="checkbox"
                    checked={advancedParameters}
                    onChange={(event) => setAdvancedParameters(event.target.checked)}
                  />
                  <span>{t("qual_life.json.checkbox")}</span>
                </label>
                {advancedParameters && (
                  <Field
                    label={t("qual_life.json.label")}
                    hint={t("qual_life.json.hint")}
                    htmlFor="qualification-case-parameters"
                  >
                    <textarea
                      id="qualification-case-parameters"
                      className="input mono"
                      rows={8}
                      value={parametersJson}
                      onChange={(event) => setParametersJson(event.target.value)}
                    />
                  </Field>
                )}
              </div>
            </details>
            {project.controls.parameters.some((parameter) => parameter.secret) && (
              <Callout tone="info" title={t("qual_life.secrets.title")}>
                {project.controls.parameters
                  .filter((parameter) => parameter.secret)
                  .map((parameter) => (
                    <div className="mono" key={parameter.name}>
                      {parameter.name} → {secretEnvironmentReference(parameter.name)}
                    </div>
                  ))}
                <span className="page-sub">{t("qual_life.secrets.note")}</span>
              </Callout>
            )}
            <div className="row">
              <Button
                variant="primary"
                disabled={
                  !selectedCase ||
                  Boolean(busy) ||
                  (selectedCaseNeedsFaultTarget &&
                    (!faultStepId || !faultActuationPath))
                }
                onClick={() => void runCase()}
              >
                {busy === "run" ? t("qual_life.running_case") : t("qual_life.run_and_sign")}
              </Button>
              <Button
                disabled={Boolean(busy)}
                onClick={() => importInput.current?.click()}
              >
                {busy === "import" ? t("qual_life.importing") : t("qual_life.import_results")}
              </Button>
              <input
                ref={importInput}
                type="file"
                accept="application/json,.json"
                hidden
                disabled={Boolean(busy)}
                onChange={(event) => {
                  void importResults(event.currentTarget.files?.[0]);
                  event.currentTarget.value = "";
                }}
              />
            </div>
          </div>
        </div>

        <details style={{ marginTop: "var(--space-5)" }}>
          <summary>{t("qual_life.add_case.summary")}</summary>
          <div className="advanced-target-body">
            <strong>{t("qual_life.guided.title")}</strong>
            <p className="page-sub">{t("qual_life.guided.sub")}</p>
            <div className="row">
              {GUIDED_FAULT_CASES.map((faultCase) => {
                const existing = cases.find(
                  (item) => item.kind === faultCase.kind,
                );
                const faultLabel = t(`qual_life.fault.${faultCase.kind}`);
                return (
                  <Button
                    key={faultCase.id}
                    disabled={Boolean(busy)}
                    onClick={() => selectGuidedFaultCase(faultCase)}
                  >
                    {existing
                      ? t("qual_life.guided.select", { label: faultLabel })
                      : t("qual_life.guided.use", { label: faultLabel })}
                  </Button>
                );
              })}
            </div>
          </div>
          <div className="grid grid-2" style={{ marginTop: "var(--space-3)" }}>
            <Field label={t("qual_life.add_case.id")} htmlFor="qualification-new-case-id">
              <input
                id="qualification-new-case-id"
                className="input mono"
                value={caseId}
                onChange={(event) => setCaseId(event.target.value)}
              />
            </Field>
            <Field label={t("qual_life.add_case.type")} htmlFor="qualification-new-case-kind">
              <select
                id="qualification-new-case-kind"
                className="input"
                value={caseKind}
                onChange={(event) =>
                  setCaseKind(event.target.value as QualificationCaseKind)
                }
              >
                <option value="representative">{t("qual_life.kind.representative")}</option>
                <option value="ambiguity">{t("qual_life.kind.ambiguity")}</option>
                <option value="wrong_identity">{t("qual_life.kind.wrong_identity")}</option>
                <option value="stale_identity">{t("qual_life.kind.stale_identity")}</option>
                <option value="weak_effect">{t("qual_life.kind.weak_effect")}</option>
                <option value="missing_effect">{t("qual_life.kind.missing_effect")}</option>
              </select>
            </Field>
          </div>
          <Field label={t("qual_life.add_case.desc")} htmlFor="qualification-new-case-description">
            <input
              id="qualification-new-case-description"
              className="input"
              value={description}
              onChange={(event) => setDescription(event.target.value)}
            />
          </Field>
          <Button disabled={Boolean(busy)} onClick={() => void addCase()}>
            {busy === "add" ? t("qual_life.add_case.adding") : t("qual_life.add_case.button")}
          </Button>
        </details>
      </Card>

      <Card id="qualification-artifact-section">
        <CardHead
          title={t("qual_life.artifact.title")}
          sub={t("qual_life.artifact.sub")}
        />
        <div className="row">
          <Pill tone={project.graph.bundle.encrypted ? "ok" : "warn"}>
            {project.graph.bundle.encrypted ? t("qual_life.artifact.encrypted") : t("qual_life.artifact.not_encrypted")}
          </Pill>
          <Pill tone={project.certification_current ? "ok" : "warn"}>
            {project.certification_current ? t("qual_life.artifact.certified") : t("qual_life.artifact.cert_required")}
          </Pill>
        </div>
        <div className="row" style={{ marginTop: "var(--space-4)" }}>
          <Button
            disabled={Boolean(busy)}
            onClick={() =>
              void artifactAction(CMD.VERSION_QUALIFICATION_WORKFLOW, "version")
            }
          >
            {t("qual_life.artifact.version_button")}
          </Button>
          <Button
            disabled={Boolean(busy)}
            onClick={() =>
              void artifactAction(CMD.SEAL_QUALIFICATION_WORKFLOW, "seal")
            }
          >
            {t("qual_life.artifact.encrypt_button")}
          </Button>
          <Button
            disabled={Boolean(busy)}
            onClick={() =>
              void artifactAction(CMD.EXPORT_QUALIFICATION_WORKFLOW, "export")
            }
          >
            {t("qual_life.artifact.export_button")}
          </Button>
          <Button
            variant={blockedDeploy ? "ghost" : "primary"}
            disabled={Boolean(busy) || Boolean(blockedDeploy)}
            aria-describedby={blockedDeploy ? "qualification-deploy-blocker" : undefined}
            onClick={() =>
              void artifactAction(CMD.DEPLOY_QUALIFICATION_WORKFLOW, "deploy")
            }
          >
            {t("qual_life.artifact.deploy_button")}
          </Button>
        </div>
        {blockedDeploy && (
          <p className="page-sub" id="qualification-deploy-blocker">
            {blockedDeploy}
          </p>
        )}
      </Card>
    </>
  );
}
