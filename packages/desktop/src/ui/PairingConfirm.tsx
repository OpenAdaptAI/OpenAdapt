// The question an `openadapt://connect` link asks before anything happens.
//
// Anyone can create a pairing code and put it in a link, so a link never
// connects this computer by itself: the engine only stages it, and nothing is
// redeemed, and no credential or Cloud address changes, until the person
// clicks Allow here. If a second, different link arrives while this question
// is waiting, the engine drops both and the window shows an error instead of
// swapping the question in place. A question that comes right after that is
// marked, because it may not be the person's own link.
//
// Cloud can't look up a pairing code without redeeming it, so the first
// question names only the host. After Allow, the engine claims and checks the
// code without making it active, and the second question (PairingSwitch)
// names the workspace and account Cloud reported. Only Switch changes this
// computer's connection; Keep, a timeout or a restart discards the new one.
// Whoever creates a code picks its workspace name, so the buttons also carry
// a short workspace ID, and a different workspace with the current one's
// name is called out.

import { useT } from "../i18n/context";
import { getActiveLocale, t as coreT } from "../i18n/core";

export type PairingPrompt = {
  status: "pending_confirm";
  request_id: string;
  host: string;
  workspace?: string | null;
  account?: string | null;
  already_paired?: boolean;
  current_host?: string | null;
  after_conflict?: boolean;
};

/** Said on a question that arrives right after two different links. */
export const AFTER_CONFLICT =
  " Two different connect links arrived a moment ago. Continue only if you just opened your own link again.";

function hostLabel(origin: string): string {
  try {
    const url = new URL(origin);
    return url.host || origin;
  } catch {
    return origin;
  }
}

export function pairingQuestion(prompt: PairingPrompt): string {
  const locale = getActiveLocale();
  const tr = (key: string, params?: Record<string, string>) =>
    coreT(key, params, { locale });
  const target = hostLabel(prompt.host);
  const namedParts = [
    prompt.workspace ? tr("ui.pairing.workspace_named", { name: prompt.workspace }) : null,
    prompt.account ? tr("ui.pairing.account_named", { name: prompt.account }) : null,
  ].filter(Boolean);
  const who = namedParts.length
    ? ` (${namedParts.join(", ")})`
    : tr("ui.pairing.who_after_allow");
  const replaces = prompt.already_paired
    ? prompt.current_host
      ? tr("ui.pairing.replaces_host", { host: hostLabel(prompt.current_host) })
      : tr("ui.pairing.replaces_cloud")
    : "";
  return (
    tr("ui.pairing.connect_question", { target, who }) +
    replaces +
    (prompt.after_conflict ? tr("ui.pairing.after_conflict") : "") +
    tr("ui.pairing.only_allow_own")
  );
}

export function PairingConfirm({
  prompt,
  onAllow,
  onDeny,
}: {
  prompt: PairingPrompt;
  onAllow: (requestId: string) => void;
  onDeny: () => void;
}) {
  const { t } = useT();
  return (
    <div
      className="pairing-notice"
      role="alertdialog"
      aria-label={t("ui.pairing.confirm_aria")}
    >
      <span>{pairingQuestion(prompt)}</span>
      <span className="allow-actions">
        <button type="button" onClick={() => onAllow(prompt.request_id)}>
          {t("common.allow")}
        </button>
        <button type="button" onClick={onDeny}>
          {t("common.not_now")}
        </button>
      </span>
    </div>
  );
}

export type Workspace = { id: string; name: string };

export type PairingSwitchPrompt = {
  status: "pending_switch";
  request_id: string;
  host: string;
  workspace: Workspace;
  account?: { email: string } | null;
  same_workspace?: boolean;
  same_name?: boolean;
  after_conflict?: boolean;
  already_paired?: boolean;
  current_host?: string | null;
  current_workspace?: Workspace | null;
};

/** The first 8 characters of a workspace ID, enough to tell two apart. */
export function shortId(id: string): string {
  return id.replace(/-/g, "").slice(0, 8);
}

function named(workspace: Workspace): string {
  return `${workspace.name} (ID ${shortId(workspace.id)})`;
}

export function switchQuestion(prompt: PairingSwitchPrompt): string {
  const locale = getActiveLocale();
  const tr = (key: string, params?: Record<string, string>) =>
    coreT(key, params, { locale });
  const account = prompt.account?.email
    ? tr("ui.pairing.as_account", { email: prompt.account.email })
    : "";
  const target = tr("ui.pairing.switch_target", {
    workspace: named(prompt.workspace),
    account,
    host: hostLabel(prompt.host),
  });
  const warning = prompt.after_conflict ? tr("ui.pairing.after_conflict") : "";
  if (!prompt.already_paired) {
    return `${target}${warning}${tr("ui.pairing.switch_only_if")}`;
  }
  const known = prompt.current_workspace;
  const current = !known
    ? tr("ui.pairing.current_unknown")
    : prompt.same_workspace
      ? tr("ui.pairing.current_same", { workspace: named(known) })
      : prompt.same_name
        ? tr("ui.pairing.current_same_name", {
            name: prompt.workspace.name,
            current: named(known),
          })
        : tr("ui.pairing.current_other", { current: named(known) });
  return `${target}${current}${warning}${tr("ui.pairing.switch_only_if")}`;
}

export function switchLabel(prompt: PairingSwitchPrompt): string {
  const locale = getActiveLocale();
  const details = [
    prompt.account?.email || null,
    `ID ${shortId(prompt.workspace.id)}`,
  ].filter(Boolean);
  return coreT(
    "ui.pairing.switch_to",
    { name: prompt.workspace.name, details: details.join(", ") },
    { locale },
  );
}

export function keepLabel(prompt: PairingSwitchPrompt): string {
  const locale = getActiveLocale();
  if (!prompt.already_paired) {
    return coreT("ui.pairing.dont_connect", undefined, { locale });
  }
  return prompt.current_workspace
    ? coreT("ui.pairing.keep_workspace", { workspace: named(prompt.current_workspace) }, { locale })
    : coreT("ui.pairing.keep_current", undefined, { locale });
}

export function PairingSwitch({
  prompt,
  onSwitch,
  onKeep,
}: {
  prompt: PairingSwitchPrompt;
  onSwitch: (requestId: string) => void;
  onKeep: () => void;
}) {
  const { t } = useT();
  return (
    <div
      className="pairing-notice"
      role="alertdialog"
      aria-label={t("ui.pairing.switch_aria", { name: prompt.workspace.name })}
    >
      <span>{switchQuestion(prompt)}</span>
      <span className="allow-actions">
        <button type="button" onClick={() => onSwitch(prompt.request_id)}>
          {switchLabel(prompt)}
        </button>
        <button type="button" onClick={onKeep}>
          {keepLabel(prompt)}
        </button>
      </span>
    </div>
  );
}
