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
  const target = hostLabel(prompt.host);
  const named = [
    prompt.workspace ? `workspace ${prompt.workspace}` : null,
    prompt.account ? `account ${prompt.account}` : null,
  ].filter(Boolean);
  const who = named.length
    ? ` (${named.join(", ")})`
    : ". OpenAdapt shows which workspace this link belongs to after you allow it";
  const replaces = prompt.already_paired
    ? prompt.current_host
      ? ` This computer is already connected to ${hostLabel(prompt.current_host)}. Your connection stays as it is unless you then choose Switch.`
      : " This computer is already connected to OpenAdapt Cloud. Your connection stays as it is unless you then choose Switch."
    : "";
  return (
    `Connect this computer to OpenAdapt Cloud at ${target}${who}.` +
    replaces +
    (prompt.after_conflict ? AFTER_CONFLICT : "") +
    " Only allow a link you just created yourself."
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
  return (
    <div
      className="pairing-notice"
      role="alertdialog"
      aria-label="Connect this computer to OpenAdapt Cloud?"
    >
      <span>{pairingQuestion(prompt)}</span>
      <span className="allow-actions">
        <button type="button" onClick={() => onAllow(prompt.request_id)}>
          Allow
        </button>
        <button type="button" onClick={onDeny}>
          Not now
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
  const account = prompt.account?.email ? ` as ${prompt.account.email}` : "";
  const target = `This link connects this computer to the workspace ${named(prompt.workspace)}${account} on ${hostLabel(prompt.host)}.`;
  const warning = prompt.after_conflict ? AFTER_CONFLICT : "";
  if (!prompt.already_paired) {
    return `${target}${warning} Switch only if this is the workspace you meant.`;
  }
  const known = prompt.current_workspace;
  const current = !known
    ? " This computer is already connected to a workspace OpenAdapt didn't record. Switching replaces that connection."
    : prompt.same_workspace
      ? ` This computer already uses ${named(known)}; switching replaces its connection.`
      : prompt.same_name
        ? ` This is a different workspace that is also named ${prompt.workspace.name}. This computer is connected to ${named(known)}. Switching replaces that connection.`
        : ` This computer is connected to ${named(known)}. Switching replaces that connection.`;
  return `${target}${current}${warning} Switch only if this is the workspace you meant.`;
}

export function switchLabel(prompt: PairingSwitchPrompt): string {
  const details = [
    prompt.account?.email || null,
    `ID ${shortId(prompt.workspace.id)}`,
  ].filter(Boolean);
  return `Switch to ${prompt.workspace.name} (${details.join(", ")})`;
}

export function keepLabel(prompt: PairingSwitchPrompt): string {
  if (!prompt.already_paired) return "Don't connect";
  return prompt.current_workspace
    ? `Keep ${named(prompt.current_workspace)}`
    : "Keep current connection";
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
  return (
    <div
      className="pairing-notice"
      role="alertdialog"
      aria-label={`Switch to ${prompt.workspace.name}?`}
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
