// The question an `openadapt://connect` link asks before anything happens.
//
// Anyone can create a pairing code and put it in a link, so a link never
// connects this computer by itself: the engine only stages it, and nothing is
// redeemed, and no credential or Cloud address changes, until the person
// clicks Allow here. Allow sends back the request id this dialog showed, so a
// second link that arrives before the click can't be allowed by it.
//
// Cloud can't look up a pairing code without redeeming it, so the workspace
// and account are named only when the engine reports them.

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
    : ". OpenAdapt can't show which workspace this link belongs to until you allow it";
  const replaces = prompt.already_paired
    ? prompt.current_host
      ? ` This computer is already connected to ${hostLabel(prompt.current_host)}. Allowing replaces that connection.`
      : " This computer is already connected to OpenAdapt Cloud. Allowing replaces that connection."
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
