// The question an `openadapt://connect` link asks before anything happens.
//
// Anyone can create a pairing code and put it in a link, so a link never
// connects this computer by itself: the engine only stages it, and nothing is
// redeemed, and no credential or Cloud address changes, until the person
// clicks Allow here. Allow sends back the request id this dialog showed, so a
// second link that arrives before the click can't be allowed by it.
//
// Cloud can't look up a pairing code without redeeming it, so the first
// question names only the host. After Allow, the engine claims and checks the
// code without making it active, and the second question (PairingSwitch)
// names the workspace and account Cloud reported. Only Switch changes this
// computer's connection; Keep, a timeout or a restart discards the new one.

export type PairingPrompt = {
  status: "pending_confirm";
  request_id: string;
  host: string;
  workspace?: string | null;
  account?: string | null;
  already_paired?: boolean;
  current_host?: string | null;
};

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
  already_paired?: boolean;
  current_host?: string | null;
  current_workspace?: Workspace | null;
};

export function switchQuestion(prompt: PairingSwitchPrompt): string {
  const account = prompt.account?.email ? ` as ${prompt.account.email}` : "";
  const target = `This link connects this computer to the workspace ${prompt.workspace.name}${account} on ${hostLabel(prompt.host)}.`;
  if (!prompt.already_paired) {
    return `${target} Switch only if this is the workspace you meant.`;
  }
  const current = prompt.current_workspace
    ? prompt.same_workspace
      ? ` This computer already uses ${prompt.current_workspace.name}; switching replaces its connection.`
      : ` This computer is connected to ${prompt.current_workspace.name}. Switching replaces that connection.`
    : " This computer is already connected to a workspace OpenAdapt didn't record. Switching replaces that connection.";
  return `${target}${current} Switch only if this is the workspace you meant.`;
}

export function keepLabel(prompt: PairingSwitchPrompt): string {
  if (!prompt.already_paired) return "Don't connect";
  return prompt.current_workspace
    ? `Keep ${prompt.current_workspace.name}`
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
          {`Switch to ${prompt.workspace.name}`}
        </button>
        <button type="button" onClick={onKeep}>
          {keepLabel(prompt)}
        </button>
      </span>
    </div>
  );
}
