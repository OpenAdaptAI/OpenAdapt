// Needs you: one inbox for every item OpenAdapt stopped on.
//
// Each card asks one plain question, says what was prevented, shows the screen
// where the run stopped, and offers only the choices the evidence allows. A
// retry is offered only when the run proved nothing was written; a possible
// save first needs a person to look at the record.
import { useEffect, useLayoutEffect, useState } from "react";
import { useT } from "../i18n/context";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { attentionCopy } from "../lib/attention";
import {
  SWITCH_LABEL,
  approverSentence,
  confirmedButNeedsLook,
  offAutomatically,
  offReasonSentence,
  whyItCameToYou,
} from "../lib/approvalMode";
import { plainResult, resultCopy } from "../lib/outcomes";
import type {
  AttentionAction,
  AttentionItem,
  AttentionScreenshot,
  RunItemResponse,
  SwitchSummary,
  TaskInputs,
} from "../lib/types";
import { Callout } from "../ui/primitives";
import {
  ChoiceButton,
  Icon,
  PageHead,
  ScreenCrop,
  Status,
  TechnicalDetails,
  relativeTime,
} from "../ui/simple";

interface Notice {
  /** Green ("ok") only for a run that was done and checked. */
  tone: "ok" | "warn" | "neutral";
  text: string;
}

const FIELD_ACRONYMS = new Set(["id", "url", "api", "sku", "po", "dob", "ssn", "ein", "zip"]);

// Short field names apps often use, in the words a person reads.
const FIELD_NAMES: Record<string, string> = {
  fname: "First name",
  lname: "Last name",
  mname: "Middle name",
  dob: "DOB",
  phone_home: "Home phone",
  postal_code: "ZIP",
  state_label: "State",
  country_code: "Country",
};

/** "dob" reads "DOB", "first_name" reads "First name". */
export function fieldLabel(field: string): string {
  const known = FIELD_NAMES[field.toLowerCase()];
  if (known) return known;
  const words = field.replace(/[_-]+/g, " ").trim();
  if (!words) return field;
  return words
    .split(/\s+/)
    .map((word, index) => {
      if (FIELD_ACRONYMS.has(word.toLowerCase())) return word.toUpperCase();
      return index === 0 ? word.charAt(0).toUpperCase() + word.slice(1) : word;
    })
    .join(" ");
}

function ItemRow({
  item,
  selected,
  onSelect,
}: {
  item: AttentionItem;
  selected: boolean;
  onSelect: () => void;
}) {
  const { t } = useT();
  const uncertain = !item.nothing_written;
  const looked = confirmedButNeedsLook(item);
  return (
    <button
      type="button"
      className={`inbox-row ${selected ? "selected" : ""}`}
      aria-current={selected ? "true" : undefined}
      onClick={onSelect}
    >
      <span className={`inbox-row-icon ${uncertain ? "warn" : "ok"}`}>
        <Icon name={uncertain ? "search" : "attention"} />
      </span>
      <span className="inbox-row-text">
        <strong>{item.task_name || t("needs_you.task_fallback")}</strong>
        <span>
          {item.label ? `${item.label}. ` : ""}
          {looked
            ? t("needs_you.row_looked")
            : uncertain
              ? t("needs_you.row_check")
              : t("needs_you.row_stopped_before")}
        </span>
      </span>
      <span className="inbox-row-age">{relativeTime(item.created_at)}</span>
    </button>
  );
}

function AttentionCard({
  item,
  busy,
  onResolve,
}: {
  item: AttentionItem;
  busy: AttentionAction | null;
  onResolve: (action: AttentionAction, recordChecked: boolean) => void;
}) {
  const { t } = useT();
  const copy = attentionCopy(item);
  const why = whyItCameToYou(item);
  const [screen, setScreen] = useState<AttentionScreenshot | null>(null);
  const [recordChecked, setRecordChecked] = useState(false);

  useLayoutEffect(() => {
    setScreen(null);
    setRecordChecked(false);
    if (item.source !== "item") return;
    void engineTry<AttentionScreenshot>(
      CMD.GET_ATTENTION_SCREENSHOT,
      { item_id: item.item_id },
      { ok: false },
    ).then(setScreen);
  }, [item.item_id, item.source]);

  const needsCheck = copy.choices.some((choice) => choice.needsRecordCheck);
  const plain = item.result
    ? plainResult(item.execution_outcome, item.transaction_outcome ?? null, {
        preActionRefusal: item.result === "did_not_start",
      })
    : null;

  return (
    <article className="attention-card" aria-labelledby={`q-${item.item_id}`}>
      <p className="attention-context">
        {item.task_name || t("needs_you.task_fallback")}
        {item.label ? <span className="attention-label">{item.label}</span> : null}
        {item.approval?.mode === "problems_only" && (
          <span className="mode-tag">
            {t("needs_you.mode_tag", { switchLabel: SWITCH_LABEL })}
          </span>
        )}
      </p>
      <h2 id={`q-${item.item_id}`}>{copy.question}</h2>
      <p className="attention-sentence">{copy.sentence}</p>
      {why && why !== copy.sentence && <p className="attention-why">{why}</p>}
      <p className={`attention-prevented ${copy.preventedTone}`}>
        <Icon name={copy.preventedTone === "ok" ? "shield" : "search"} />
        <span>{copy.prevented}</span>
      </p>

      {item.halt_kind === "wrong_record" && (item.expected || item.observed) && (
        <div className="compare">
          <div>
            <span>{t("needs_you.compare_given")}</span>
            <strong className="mono">{item.expected || t("common.not_recorded")}</strong>
          </div>
          <div className="compare-diff">
            <span>{t("needs_you.compare_screen")}</span>
            <strong className="mono">{item.observed || t("common.not_recorded")}</strong>
          </div>
        </div>
      )}

      {item.halt_kind === "save_not_confirmed" && (item.field_diffs?.length ?? 0) > 0 && (
        <div className="field-diffs" aria-label={t("needs_you.diffs_head")}>
          <p className="field-diffs-head">{t("needs_you.diffs_head")}</p>
          <ul>
            {item.field_diffs!.map((diff) => (
              <li key={diff.field}>
                <strong>{fieldLabel(diff.field)}.</strong>{" "}
                <span>
                  {t("needs_you.diffs_typed")}{" "}
                  <span className="mono">{diff.typed || t("needs_you.diffs_blank")}</span>.
                </span>{" "}
                <span className="field-diff-on-file">
                  {t("needs_you.diffs_on_file")}{" "}
                  <span className="mono">{diff.on_file || t("needs_you.diffs_blank")}</span>
                </span>
              </li>
            ))}
          </ul>
          <p className="field-diffs-note">{t("needs_you.diffs_note")}</p>
        </div>
      )}

      {screen?.ok && screen.data_url && (
        <ScreenCrop
          dataUrl={screen.data_url}
          width={screen.width ?? 0}
          height={screen.height ?? 0}
          focus={screen.focus}
          caption={t("needs_you.screen_caption")}
          provenance={t("needs_you.screen_provenance")}
        />
      )}

      {needsCheck && (
        <label className="record-check">
          <input
            type="checkbox"
            checked={recordChecked}
            onChange={(event) => setRecordChecked(event.target.checked)}
          />
          <span>{t("needs_you.record_checked_label")}</span>
        </label>
      )}

      <div className="choices" role="group" aria-label={t("needs_you.choices_aria")}>
        {copy.choices.map((choice) => (
          <ChoiceButton
            key={choice.action}
            tone={choice.primary ? "primary" : "default"}
            title={busy === choice.action ? t("common.working") : choice.title}
            sub={choice.sub}
            disabled={busy !== null || (choice.needsRecordCheck === true && !recordChecked)}
            onClick={() => onResolve(choice.action, recordChecked)}
          />
        ))}
      </div>

      <TechnicalDetails>
        <dl className="technical-list">
          <dt>{t("needs_you.tech.result")}</dt>
          <dd>{plain ? resultCopy(plain).label : t("common.not_recorded")}</dd>
          <dt>{t("needs_you.tech.execution_outcome")}</dt>
          <dd className="mono">{item.execution_outcome || "none"}</dd>
          <dt>{t("needs_you.tech.transaction_outcome")}</dt>
          <dd className="mono">{item.transaction_outcome || "none"}</dd>
          {item.approval && (
            <>
              <dt>{t("needs_you.tech.approval_mode")}</dt>
              <dd className="mono">
                {[
                  item.approval.mode ?? "unknown",
                  item.approval.decision ?? "unknown",
                  item.approval.reason,
                  item.approval.failed_check
                    ? `${item.approval.failed_check.code}:${item.approval.failed_check.detail}`
                    : null,
                  item.approval.switch_off_reason
                    ? `switch_off:${item.approval.switch_off_reason}`
                    : null,
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </dd>
              {(item.approval.approvers ?? []).length > 0 && (
                <>
                  <dt>{t("needs_you.tech.decided_by")}</dt>
                  <dd>
                    <ul style={{ margin: 0, paddingLeft: 18 }} data-testid="item-approvers">
                      {(item.approval.approvers ?? []).map((approver, index) => (
                        <li key={index}>{approverSentence(approver)}</li>
                      ))}
                    </ul>
                  </dd>
                </>
              )}
            </>
          )}
          {item.halt_step && (
            <>
              <dt>{t("needs_you.tech.stopped_at")}</dt>
              <dd className="mono">{item.halt_step}</dd>
            </>
          )}
          {item.halt_reason && (
            <>
              <dt>{t("needs_you.tech.engine_reason")}</dt>
              <dd>{item.halt_reason}</dd>
            </>
          )}
          {item.run_id && (
            <>
              <dt>{t("needs_you.tech.run")}</dt>
              <dd className="mono">{item.run_id}</dd>
            </>
          )}
        </dl>
      </TechnicalDetails>
    </article>
  );
}

export function NeedsYou({
  onTeach,
  onChanged,
  onReviewStops,
}: {
  onTeach: (workflowId: string) => void;
  onChanged: () => void;
  /** Open the one-card-at-a-time queue (Review stops). */
  onReviewStops?: () => void;
}) {
  const { t } = useT();
  const [items, setItems] = useState<AttentionItem[] | null>(null);
  const [switches, setSwitches] = useState<SwitchSummary[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [busy, setBusy] = useState<AttentionAction | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);

  async function refresh(): Promise<AttentionItem[]> {
    const response = await engineTry<{
      ok: boolean;
      items: AttentionItem[];
      switches?: SwitchSummary[];
    }>(CMD.LIST_ATTENTION_ITEMS, {}, { ok: false, items: [] });
    const next = response.items ?? [];
    setItems(next);
    setSwitches(response.switches ?? []);
    setSelectedId((current) =>
      current && next.some((item) => item.item_id === current)
        ? current
        : (next[0]?.item_id ?? null),
    );
    return next;
  }

  useEffect(() => {
    void refresh();
  }, []);

  const selected = items?.find((item) => item.item_id === selectedId) ?? null;

  async function resolve(item: AttentionItem, action: AttentionAction, recordChecked: boolean) {
    setBusy(action);
    setNotice(null);
    try {
      const extra: Record<string, unknown> = {};
      if (action === "retry" || action === "retry_after_check") {
        const inputs = await engineTry<TaskInputs>(
          CMD.GET_TASK_INPUTS,
          { workflow_id: item.workflow_id },
          { ok: false, workflow_id: item.workflow_id },
        );
        if (inputs.target) extra.target = inputs.target;
      }
      const response = await engineInvoke<RunItemResponse & { resolved?: unknown }>(
        CMD.RESOLVE_ATTENTION_ITEM,
        {
          item_id: item.item_id,
          action,
          record_checked: recordChecked,
          ...extra,
        },
      );
      if (!response.ok) {
        setNotice({
          tone: "warn",
          text: response.error || t("needs_you.error_resolve"),
        });
        return;
      }
      if (action === "teach") {
        onTeach(item.workflow_id);
        return;
      }
      if (response.item) {
        const copy = resultCopy(
          plainResult(response.item.execution_outcome, response.item.transaction_outcome ?? null, {
            preActionRefusal: response.item.result === "did_not_start",
          }),
        );
        setNotice({
          tone: copy.tone === "ok" ? "ok" : "warn",
          text: t("needs_you.ran_again", { label: copy.label, sentence: copy.sentence }),
        });
      } else {
        // A person closed the item; nothing was checked, so no green.
        setNotice({ tone: "neutral", text: t("needs_you.closed_notice") });
      }
      await refresh();
      onChanged();
    } catch (error) {
      setNotice({ tone: "warn", text: String(error) });
    } finally {
      setBusy(null);
    }
  }

  const onlyProblems = switches.some((entry) => entry.state === "on");
  const switchedOff = switches.filter(
    (entry) => entry.state === "off" && offAutomatically(entry.off_reason),
  );

  return (
    <div className="content simple wide">
      <PageHead
        title={t("needs_you.title")}
        sub={
          onlyProblems
            ? t("needs_you.sub_only_problems", { switchLabel: SWITCH_LABEL })
            : t("needs_you.sub_default")
        }
        action={
          onReviewStops && items && items.length > 0 ? (
            <button type="button" className="btn btn-primary" onClick={onReviewStops}>
              {t("needs_you.review_one_by_one")}
            </button>
          ) : undefined
        }
      />
      {switchedOff.map((entry) => (
        <div className="attention-banner switch-banner" role="status" key={entry.workflow_id}>
          <Icon name="attention" />
          <span>
            <strong>
              {t("needs_you.switch_off_banner", {
                switchLabel: SWITCH_LABEL,
                forTask: entry.task_name
                  ? t("needs_you.switch_off_for_task", { task: entry.task_name })
                  : "",
              })}
            </strong>{" "}
            {offReasonSentence(entry.off_reason, { step: entry.off_step })}{" "}
            {t("needs_you.switch_off_admin")}
          </span>
        </div>
      ))}
      {notice && (
        <div className={`notice ${notice.tone}`} role="status">
          <Icon name={notice.tone === "warn" ? "attention" : "check"} />
          <span>{notice.text}</span>
        </div>
      )}
      {items === null ? (
        <p className="simple-sub">{t("common.loading")}</p>
      ) : items.length === 0 ? (
        <div className="calm-empty">
          <Status tone="neutral" icon="check">
            {t("needs_you.empty_status")}
          </Status>
          <p>{t("needs_you.empty_body")}</p>
        </div>
      ) : (
        <div className="inbox">
          <nav className="inbox-list" aria-label={t("needs_you.inbox_aria")}>
            {items.map((item) => (
              <ItemRow
                key={item.item_id}
                item={item}
                selected={item.item_id === selectedId}
                onSelect={() => setSelectedId(item.item_id)}
              />
            ))}
          </nav>
          <div className="inbox-detail">
            {selected ? (
              <AttentionCard
                key={selected.item_id}
                item={selected}
                busy={busy}
                onResolve={(action, checked) => void resolve(selected, action, checked)}
              />
            ) : (
              <Callout title={t("needs_you.choose_title")}>{t("needs_you.choose_body")}</Callout>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
