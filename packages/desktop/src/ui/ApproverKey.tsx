// The approver key: what makes "Approve and save" count as a person's answer.
//
// On a Mac the engine keeps the key behind Touch ID (or the login password):
// setup is this one block and one prompt, and each approval prompts again.
// Elsewhere the key is set up once at a terminal, and this shows the steps.
// The key itself never reaches the window; only its status does.
import { useCallback, useEffect, useState } from "react";
import { useT } from "../i18n/context";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import type { ApproverKeyStatus } from "../lib/types";
import { Button, Card, CardHead, Callout } from "./primitives";
import { Icon } from "./simple";

export function useApproverKey(): {
  status: ApproverKeyStatus | null;
  refresh: () => Promise<void>;
} {
  const [status, setStatus] = useState<ApproverKeyStatus | null>(null);
  const refresh = useCallback(async () => {
    const next = await engineTry<ApproverKeyStatus | null>(CMD.GET_APPROVER_KEY, {}, null);
    setStatus(next && next.ok ? next : null);
  }, []);
  useEffect(() => {
    void refresh();
  }, [refresh]);
  return { status, refresh };
}

async function setUp(replace: boolean): Promise<ApproverKeyStatus> {
  try {
    return await engineInvoke<ApproverKeyStatus>(CMD.SET_UP_APPROVER_KEY, { replace });
  } catch (failure) {
    return {
      ok: false,
      error: `OpenAdapt couldn't set up the approver key. Nothing changed. (${String(failure)})`,
    };
  }
}

/** The one-screen setup shown in place of Approve until the key exists. */
export function ApproverKeySetup({ onReady }: { onReady: () => void | Promise<void> }) {
  const { t } = useT();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function start() {
    setBusy(true);
    setError("");
    const result = await setUp(false);
    setBusy(false);
    if (!result.ok || !result.set_up) {
      setError(result.error || t("ui.approver_key.setup_error"));
      return;
    }
    await onReady();
  }

  return (
    <section className="approver-setup" aria-labelledby="approver-setup-title">
      <h3 id="approver-setup-title">{t("ui.approver_key.setup_title")}</h3>
      <p className="simple-sub">{t("ui.approver_key.setup_sub")}</p>
      {error && (
        <p className="notice warn" role="alert">
          <Icon name="attention" />
          <span>{error}</span>
        </p>
      )}
      <div className="check-actions">
        <Button variant="primary" disabled={busy} onClick={() => void start()}>
          {busy ? t("ui.approver_key.waiting_touch_id") : t("ui.approver_key.setup_button")}
        </Button>
      </div>
    </section>
  );
}

/** Settings: see, replace or remove this computer's approver key. */
export function ApproverKeyCard() {
  const { t } = useT();
  const { status, refresh } = useApproverKey();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [confirmRemove, setConfirmRemove] = useState(false);

  if (!status) return null;

  async function replace() {
    setBusy(true);
    setError("");
    const result = await setUp(status?.set_up ?? false);
    setBusy(false);
    if (!result.ok) setError(result.error || t("ui.approver_key.error_unchanged"));
    await refresh();
  }

  async function remove() {
    setBusy(true);
    setError("");
    try {
      const result = await engineInvoke<ApproverKeyStatus>(CMD.REMOVE_APPROVER_KEY, {});
      if (!result.ok) setError(result.error || t("ui.approver_key.error_remove"));
    } catch (failure) {
      setError(t("ui.approver_key.error_remove_detail", { error: String(failure) }));
    }
    setBusy(false);
    setConfirmRemove(false);
    await refresh();
  }

  return (
    <Card>
      <CardHead
        title={t("ui.approver_key.card_title")}
        sub={
          !status.supported
            ? t("ui.approver_key.sub_unsupported")
            : status.set_up
              ? t("ui.approver_key.sub_set_up")
              : t("ui.approver_key.sub_not_set_up")
        }
      />
      {!status.supported && status.instructions && (
        <p className="simple-sub">{status.instructions}</p>
      )}
      {status.supported && (
        <div className="row">
          {status.set_up && status.fingerprint && (
            <span className="page-sub mono">{status.fingerprint}</span>
          )}
          <Button variant={status.set_up ? "ghost" : "primary"} disabled={busy} onClick={() => void replace()}>
            {status.set_up ? t("ui.approver_key.replace_button") : t("ui.approver_key.setup_button")}
          </Button>
          {status.stored &&
            (confirmRemove ? (
              <>
                <Button variant="danger" disabled={busy} onClick={() => void remove()}>
                  {t("ui.approver_key.remove_button")}
                </Button>
                <Button disabled={busy} onClick={() => setConfirmRemove(false)}>
                  {t("ui.approver_key.keep_button")}
                </Button>
              </>
            ) : (
              <Button variant="danger" disabled={busy} onClick={() => setConfirmRemove(true)}>
                {t("ui.approver_key.remove_prompt_button")}
              </Button>
            ))}
        </div>
      )}
      {confirmRemove && (
        <Callout tone="warn" title={t("ui.approver_key.confirm_remove_title")}>
          {t("ui.approver_key.confirm_remove_body")}
        </Callout>
      )}
      {error && (
        <Callout tone="warn" title={t("ui.approver_key.error_title")}>
          {error}
        </Callout>
      )}
    </Card>
  );
}
