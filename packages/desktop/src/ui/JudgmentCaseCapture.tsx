import { useMemo, useState } from "react";
import { useT } from "../i18n/context";
import type {
  JudgmentFactFieldV1,
  JudgmentCaseCaptureContextV1,
  JudgmentCaseV1,
  JudgmentDispositionV1,
  LocalEvidenceRefV1,
} from "../lib/types";
import { Button, Callout, Card, CardHead, Pill, SegControl } from "./primitives";

type FactValue = boolean | number | string;

type JudgmentSource = "demonstration" | "counterfactual" | "policy_review" | "fault";

const dispositionOptions: { value: JudgmentDispositionV1; label: string }[] = [
  { value: "automatic_rule", label: "Rule candidate" },
  { value: "human_node", label: "Keep human decision" },
  { value: "more_evidence_required", label: "More examples" },
];

function caseId(): string {
  return `judgment_case_${crypto.randomUUID()}`;
}

function initialFacts(context: JudgmentCaseCaptureContextV1): Record<string, FactValue> {
  return Object.fromEntries(
    Object.entries(context.fact_schema.fields).map(([name, field]) => [
      name,
      field.type === "boolean" ? false : field.type === "integer" || field.type === "number" ? 0 : "",
    ]),
  );
}

function factFingerprint(facts: Record<string, FactValue>): string {
  return JSON.stringify(
    Object.entries(facts).sort(([left], [right]) => left.localeCompare(right)),
  );
}

function newRef(): LocalEvidenceRefV1 {
  return { relative_path: "", sha256: "", kind: "document" };
}

/**
 * Collect reviewed examples and counterfactuals for a single existing Flow
 * decision. This component has no runner, signer, or remote-delivery path.
 */
export function JudgmentCaseCapture({
  context,
  onCapture,
}: {
  context: JudgmentCaseCaptureContextV1;
  onCapture: (caseItems: JudgmentCaseV1[]) => Promise<void>;
}) {
  const { t, tp } = useT();
  const [source, setSource] = useState<JudgmentSource>("demonstration");
  const [sourceRefSha256, setSourceRefSha256] = useState("");
  const [facts, setFacts] = useState<Record<string, FactValue>>(() => initialFacts(context));
  const [optionId, setOptionId] = useState("");
  const [reviewedRuleId, setReviewedRuleId] = useState("");
  const [reviewerRole, setReviewerRole] = useState(context.authorized_roles[0] || "");
  const [reviewerPrincipalRef, setReviewerPrincipalRef] = useState("");
  const [addContrast, setAddContrast] = useState(false);
  const [contrastFacts, setContrastFacts] = useState<Record<string, FactValue>>(() =>
    initialFacts(context),
  );
  const [contrastOptionId, setContrastOptionId] = useState("");
  const [disposition, setDisposition] =
    useState<JudgmentDispositionV1>("human_node");
  const [evidence, setEvidence] = useState<LocalEvidenceRefV1[]>([]);
  const [note, setNote] = useState<LocalEvidenceRefV1 | null>(null);
  const [contrastCaseIds, setContrastCaseIds] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  const conflicts = useMemo(() => {
    const groups = new Map<string, Set<string>>();
    for (const item of context.cases) {
      if (!item.option_id) continue;
      const options = groups.get(factFingerprint(item.facts)) || new Set<string>();
      options.add(item.option_id);
      groups.set(factFingerprint(item.facts), options);
    }
    return [...groups.values()].filter((options) => options.size > 1).length;
  }, [context.cases]);
  const missingContrast = useMemo(
    () => contrastCaseIds.filter((id) => !context.cases.some((item) => item.id === id)),
    [context.cases, contrastCaseIds],
  );

  function validateReference(reference: LocalEvidenceRefV1, label: string): string | null {
    if (!reference.relative_path.trim() || !reference.sha256.trim() || !reference.kind.trim()) {
      return t("ui.judgment.err_ref_fields", { label });
    }
    if (!/^[a-f0-9]{64}$/i.test(reference.sha256.trim())) {
      return t("ui.judgment.err_ref_sha", { label });
    }
    return null;
  }

  async function capture() {
    setError("");
    const pairedRule = disposition === "automatic_rule" && addContrast;
    if (!/^[a-f0-9]{64}$/i.test(sourceRefSha256.trim())) {
      setError(t("ui.judgment.err_source_sha"));
      return;
    }
    if (!reviewerRole || !context.authorized_roles.includes(reviewerRole)) {
      setError(t("ui.judgment.err_reviewer_role"));
      return;
    }
    if (!/^[a-f0-9]{64}$/i.test(reviewerPrincipalRef.trim())) {
      setError(t("ui.judgment.err_reviewer_sha"));
      return;
    }
    if (disposition === "automatic_rule" && (!optionId || !reviewedRuleId.trim())) {
      setError(t("ui.judgment.err_rule_fields"));
      return;
    }
    if (!evidence.length) {
      setError(t("ui.judgment.err_no_evidence"));
      return;
    }
    for (const [index, reference] of evidence.entries()) {
      const invalid = validateReference(reference, t("ui.judgment.evidence_ref_n", { n: index + 1 }));
      if (invalid) return setError(invalid);
    }
    if (note) {
      const invalid = validateReference(note, t("ui.judgment.local_review_note"));
      if (invalid) return setError(invalid);
    }
    if (missingContrast.length) {
      setError(t("ui.judgment.err_contrast_saved"));
      return;
    }
    if (pairedRule && factFingerprint(facts) === factFingerprint(contrastFacts)) {
      setError(t("ui.judgment.err_contrast_same"));
      return;
    }
    if (pairedRule && !contrastOptionId) {
      setError(t("ui.judgment.err_contrast_branch"));
      return;
    }
    setBusy(true);
    try {
      const primaryId = caseId();
      const contrastId = pairedRule ? caseId() : null;
      const common = {
        decision: context.decision,
        fact_schema_sha256: context.fact_schema_sha256,
        local_evidence: evidence,
        review_note_ref: note,
        reviewed_rule_id: disposition === "automatic_rule" ? reviewedRuleId.trim() : null,
      };
      const primary: JudgmentCaseV1 = {
        ...common,
        id: primaryId,
        facts,
        provenance: {
          source,
          source_ref_sha256: sourceRefSha256.trim(),
          reviewer_role: reviewerRole,
          reviewer_principal_ref_sha256: reviewerPrincipalRef.trim(),
        },
        disposition,
        option_id: disposition === "automatic_rule" ? optionId : null,
        contrast_case_ids: contrastId ? [...contrastCaseIds, contrastId] : contrastCaseIds,
      };
      const pair = contrastId
        ? [{
            ...common,
            id: contrastId,
            facts: contrastFacts,
            provenance: {
              source: "counterfactual" as const,
              source_ref_sha256: sourceRefSha256.trim(),
              reviewer_role: reviewerRole,
              reviewer_principal_ref_sha256: reviewerPrincipalRef.trim(),
            },
            disposition: "automatic_rule" as const,
            option_id: contrastOptionId,
            contrast_case_ids: [primaryId],
          } satisfies JudgmentCaseV1]
        : [];
      await onCapture([primary, ...pair]);
      setFacts(initialFacts(context));
      setOptionId("");
      setReviewedRuleId("");
      setEvidence([]);
      setNote(null);
      setContrastCaseIds([]);
      setAddContrast(false);
      setContrastFacts(initialFacts(context));
      setContrastOptionId("");
    } catch (reason) {
      setError(String(reason));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card id="qualification-judgment-cases-section">
      <CardHead
        title={t("ui.judgment.title")}
        sub={t("ui.judgment.sub")}
      />
      <Callout tone="info" title={t("ui.judgment.callout_title")}>
        {t("ui.judgment.callout_body")}
      </Callout>

      <div className="grid grid-2" style={{ marginTop: "var(--space-4)" }}>
        <div className="field">
          <label>{t("ui.judgment.case_source")}</label>
          <SegControl
            value={source}
            onChange={setSource}
            options={[
              { value: "demonstration", label: t("ui.judgment.src.demonstration") },
              { value: "counterfactual", label: t("ui.judgment.src.counterfactual") },
              { value: "policy_review", label: t("ui.judgment.src.policy_review") },
              { value: "fault", label: t("ui.judgment.src.fault") },
            ]}
          />
        </div>
        <div className="field">
          <label htmlFor="judgment-reviewer-role">{t("ui.judgment.reviewer_role")}</label>
          <select
            id="judgment-reviewer-role"
            className="input"
            value={reviewerRole}
            onChange={(event) => setReviewerRole(event.target.value)}
          >
            <option value="">{t("ui.judgment.select_role")}</option>
            {context.authorized_roles.map((role) => <option key={role} value={role}>{role}</option>)}
          </select>
        </div>
        <div className="field">
          <label htmlFor="judgment-reviewer-digest">{t("ui.judgment.reviewer_digest")}</label>
          <input
            id="judgment-reviewer-digest"
            className="input mono"
            value={reviewerPrincipalRef}
            onChange={(event) => setReviewerPrincipalRef(event.target.value)}
            placeholder={t("ui.judgment.reviewer_digest_ph")}
          />
        </div>
        <div className="field">
          <label htmlFor="judgment-source-digest">{t("ui.judgment.source_digest")}</label>
          <input
            id="judgment-source-digest"
            className="input mono"
            value={sourceRefSha256}
            onChange={(event) => setSourceRefSha256(event.target.value)}
            placeholder={t("ui.judgment.source_digest_ph")}
          />
          <span className="page-sub">{t("ui.judgment.source_digest_hint")}</span>
        </div>
        <div className="field">
          <label htmlFor="judgment-option">{t("ui.judgment.branch_label")}</label>
          <select
            id="judgment-option"
            className="input"
            value={optionId}
            onChange={(event) => setOptionId(event.target.value)}
            disabled={disposition !== "automatic_rule"}
          >
            <option value="">{t("ui.judgment.select_branch")}</option>
            {context.options.map((option) => (
              <option key={option.id} value={option.id}>
                {option.label}
              </option>
            ))}
          </select>
        </div>
      </div>

      <details open>
        <summary>{t("ui.judgment.facts_summary")}</summary>
        <div className="grid grid-2" style={{ marginTop: "var(--space-3)" }}>
          {Object.entries(context.fact_schema.fields).map(([name, field]) => (
            <div className="field" key={name}>
              <label htmlFor={`judgment-fact-${name}`}>{name.replace(/_/g, " ")}</label>
              {field.type === "boolean" ? (
                <select
                  id={`judgment-fact-${name}`}
                  className="input"
                  value={String(facts[name])}
                  onChange={(event) =>
                    setFacts((current) => ({ ...current, [name]: event.target.value === "true" }))
                  }
                >
                  <option value="false">{t("ui.judgment.no")}</option>
                  <option value="true">{t("ui.judgment.yes")}</option>
                </select>
              ) : field.type === "enum" ? (
                <select
                  id={`judgment-fact-${name}`}
                  className="input"
                  value={String(facts[name])}
                  onChange={(event) => setFacts((current) => ({ ...current, [name]: event.target.value }))}
                >
                  <option value="">{t("ui.judgment.select_value")}</option>
                  {(field.allowed_values || []).map((value) => (
                    <option key={value} value={value}>{value}</option>
                  ))}
                </select>
              ) : (
                <input
                  id={`judgment-fact-${name}`}
                  className="input"
                  type={field.type === "integer" || field.type === "number" ? "number" : "text"}
                  value={String(facts[name])}
                  onChange={(event) =>
                    setFacts((current) => ({
                      ...current,
                      [name]: field.type === "integer" || field.type === "number"
                        ? Number(event.target.value)
                        : event.target.value,
                    }))
                  }
                />
              )}
              <span className="page-sub mono">{field.type}</span>
            </div>
          ))}
        </div>
      </details>

      <details>
        <summary>{t("ui.judgment.evidence_summary")}</summary>
        <p className="page-sub">{t("ui.judgment.evidence_hint")}</p>
        {evidence.map((reference, index) => (
          <EvidenceReference
            key={`evidence-${index}`}
            label={t("ui.judgment.evidence_ref_n", { n: index + 1 })}
            value={reference}
            onChange={(next) => setEvidence((current) => current.map((item, itemIndex) => itemIndex === index ? next : item))}
            onRemove={() => setEvidence((current) => current.filter((_, itemIndex) => itemIndex !== index))}
          />
        ))}
        <Button onClick={() => setEvidence((current) => [...current, newRef()])}>{t("ui.judgment.add_evidence")}</Button>
        <div style={{ marginTop: "var(--space-3)" }}>
          {note ? (
            <EvidenceReference
              label={t("ui.judgment.optional_note")}
              value={note}
              onChange={setNote}
              onRemove={() => setNote(null)}
            />
          ) : (
            <Button onClick={() => setNote(newRef())}>{t("ui.judgment.add_note")}</Button>
          )}
        </div>
      </details>

      <details open>
        <summary>{t("ui.judgment.disposition_summary")}</summary>
        <div style={{ marginTop: "var(--space-3)" }}>
          <SegControl
            value={disposition}
            onChange={(next) => {
              setDisposition(next);
              if (next !== "automatic_rule") setAddContrast(false);
            }}
            options={dispositionOptions.map((opt) => ({
              value: opt.value,
              label: t(`ui.judgment.disp.${opt.value}`),
            }))}
          />
          <p className="page-sub">
            {disposition === "automatic_rule" && t("ui.judgment.disp_hint.automatic_rule")}
            {disposition === "human_node" && t("ui.judgment.disp_hint.human_node")}
            {disposition === "more_evidence_required" && t("ui.judgment.disp_hint.more_evidence_required")}
          </p>
          {disposition === "automatic_rule" && (
            <>
              <div className="field">
              <label htmlFor="judgment-reviewed-rule">{t("ui.judgment.reviewed_rule_label")}</label>
              <input
                id="judgment-reviewed-rule"
                className="input mono"
                value={reviewedRuleId}
                onChange={(event) => setReviewedRuleId(event.target.value)}
                placeholder={t("ui.judgment.reviewed_rule_ph")}
              />
              </div>
              <label className="checkbox-row" style={{ marginTop: "var(--space-3)" }}>
                <input
                  type="checkbox"
                  checked={addContrast}
                  onChange={(event) => setAddContrast(event.target.checked)}
                />
                {t("ui.judgment.add_contrast_now")}
              </label>
              <span className="page-sub">{t("ui.judgment.contrast_hint")}</span>
              {addContrast && (
                <div className="card-inset" style={{ marginTop: "var(--space-3)" }}>
                  <strong>{t("ui.judgment.contrasting_case")}</strong>
                  <div className="grid grid-2" style={{ marginTop: "var(--space-3)" }}>
                    {Object.entries(context.fact_schema.fields).map(([name, field]) => (
                      <FactInput
                        key={name}
                        name={name}
                        field={field}
                        facts={contrastFacts}
                        onChange={(next) => setContrastFacts((current) => ({ ...current, [name]: next }))}
                        prefix="contrast"
                      />
                    ))}
                  </div>
                  <div className="field">
                    <label htmlFor="judgment-contrast-option">{t("ui.judgment.contrast_branch_label")}</label>
                    <select
                      id="judgment-contrast-option"
                      className="input"
                      value={contrastOptionId}
                      onChange={(event) => setContrastOptionId(event.target.value)}
                    >
                      <option value="">{t("ui.judgment.select_branch")}</option>
                      {context.options.map((option) => <option key={option.id} value={option.id}>{option.label}</option>)}
                    </select>
                  </div>
                </div>
              )}
            </>
          )}
        </div>
        {context.cases.length > 0 && (
          <div className="field" style={{ marginTop: "var(--space-3)" }}>
            <label>{t("ui.judgment.contrast_cases_label")}</label>
            {context.cases.map((item) => (
              <label className="checkbox-row" key={item.id}>
                <input
                  type="checkbox"
                  checked={contrastCaseIds.includes(item.id)}
                  onChange={(event) => setContrastCaseIds((current) => event.target.checked ? [...current, item.id] : current.filter((id) => id !== item.id))}
                />
                {item.id}
              </label>
            ))}
          </div>
        )}
      </details>

      <div className="card-inset" style={{ marginTop: "var(--space-4)" }}>
        <div className="row">
          <strong>{t("ui.judgment.coverage_title")}</strong>
          <span className="spacer" />
          <Pill tone={conflicts ? "warn" : "ok"}>
            {conflicts ? tp("ui.judgment.conflicts", conflicts) : t("ui.judgment.no_conflicts")}
          </Pill>
        </div>
        <p className="page-sub">
          {tp("ui.judgment.saved_cases", context.cases.length)} {t("ui.judgment.conflict_note")}
        </p>
      </div>

      {error && <Callout tone="crit" title={t("ui.judgment.error_title")}>{error}</Callout>}
      <div className="row" style={{ marginTop: "var(--space-4)" }}>
        <Button variant="primary" disabled={busy} onClick={() => void capture()} data-testid="capture-judgment-case">
          {busy ? t("teach.saving") : t("ui.judgment.save_button")}
        </Button>
        <span className="page-sub">{t("ui.judgment.save_note")}</span>
      </div>
    </Card>
  );
}

function FactInput({
  name,
  field,
  facts,
  onChange,
  prefix,
}: {
  name: string;
  field: JudgmentFactFieldV1;
  facts: Record<string, FactValue>;
  onChange: (value: FactValue) => void;
  prefix: string;
}) {
  const { t } = useT();
  const inputId = `judgment-${prefix}-fact-${name}`;
  return (
    <div className="field">
      <label htmlFor={inputId}>{name.replace(/_/g, " ")}</label>
      {field.type === "boolean" ? (
        <select id={inputId} className="input" value={String(facts[name])} onChange={(event) => onChange(event.target.value === "true")}>
          <option value="false">{t("ui.judgment.no")}</option>
          <option value="true">{t("ui.judgment.yes")}</option>
        </select>
      ) : field.type === "enum" ? (
        <select id={inputId} className="input" value={String(facts[name])} onChange={(event) => onChange(event.target.value)}>
          <option value="">{t("ui.judgment.select_value")}</option>
          {(field.allowed_values || []).map((value) => <option key={value} value={value}>{value}</option>)}
        </select>
      ) : (
        <input
          id={inputId}
          className="input"
          type={field.type === "integer" || field.type === "number" ? "number" : "text"}
          value={String(facts[name])}
          onChange={(event) => onChange(field.type === "integer" || field.type === "number" ? Number(event.target.value) : event.target.value)}
        />
      )}
      <span className="page-sub mono">{field.type}</span>
    </div>
  );
}

function EvidenceReference({
  label,
  value,
  onChange,
  onRemove,
}: {
  label: string;
  value: LocalEvidenceRefV1;
  onChange: (value: LocalEvidenceRefV1) => void;
  onRemove: () => void;
}) {
  const { t } = useT();
  return (
    <div className="card-inset" style={{ marginBottom: "var(--space-3)" }}>
      <div className="grid grid-3">
        <div className="field">
          <label>{t("ui.judgment.ref.local_path")}</label>
          <input className="input mono" aria-label={t("ui.judgment.ref.local_path_aria", { label })} value={value.relative_path} onChange={(event) => onChange({ ...value, relative_path: event.target.value })} />
        </div>
        <div className="field">
          <label>SHA-256</label>
          <input className="input mono" aria-label={`${label} SHA-256`} value={value.sha256} onChange={(event) => onChange({ ...value, sha256: event.target.value })} />
        </div>
        <div className="field">
          <label>{t("ui.judgment.ref.kind")}</label>
          <select
            className="input"
            aria-label={t("ui.judgment.ref.kind_aria", { label })}
            value={value.kind}
            onChange={(event) =>
              onChange({
                ...value,
                kind: event.target.value as LocalEvidenceRefV1["kind"],
              })
            }
          >
            <option value="frame">{t("ui.judgment.ref.kind_frame")}</option>
            <option value="recording">{t("ui.judgment.ref.kind_recording")}</option>
            <option value="report">{t("ui.judgment.ref.kind_report")}</option>
            <option value="document">{t("ui.judgment.ref.kind_document")}</option>
            <option value="system_read">{t("ui.judgment.ref.kind_system_read")}</option>
          </select>
        </div>
      </div>
      <Button onClick={onRemove}>{t("portal_screen.devices.remove")}</Button>
    </div>
  );
}
