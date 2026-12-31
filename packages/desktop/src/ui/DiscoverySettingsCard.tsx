// Settings card for Discovery: what it may observe, what the organization's
// policy leaves of that, and what it found. Shadow mode's worker feeds it.
import { useCallback, useEffect, useState } from "react";
import { CMD, EVT, engineInvoke, engineTry, onEngineEvent } from "../lib/engine";
import type { DiscoveryBackground } from "../lib/shadowMode";
import { Button, Callout, Card, CardHead, Field, Pill } from "./primitives";

type Tier = "L0_off" | "L1_structural" | "L2_local_semantic";
type ScopeKind = "app" | "vdi" | "origin";

interface ScopeLists {
  allowlist_apps: string[];
  allowlist_vdi_windows: string[];
  allowed_origins: string[];
}

interface OrgPolicyState {
  state: "none" | "active" | "malformed" | "unavailable";
  source: string;
  enforced: boolean;
  fail_closed: boolean;
  narrowed: string[];
  max_tier: Tier;
}

interface DiscoveryPolicyState extends ScopeLists {
  tier: Tier;
  vault_auth_provider: string;
  min_repeats: number;
  active_workspace_id?: string;
  /** Approvals given to one client only. */
  workspace_scopes?: Record<string, Partial<ScopeLists>>;
  effective?: ScopeLists & { tier: Tier; vault_auth_provider: string };
  org_policy?: OrgPolicyState;
  /** Present once Shadow mode's service exists. */
  background?: DiscoveryBackground;
}

interface Reply {
  ok: boolean;
  error?: string;
}

interface ScopeCandidate {
  key: string;
  kind: string;
  value: string;
  workspace_id?: string;
  seen_count: number;
}

interface DiscoveryProposal {
  client_id?: string;
  title: string;
  suggested_title?: string;
  occurrences: number;
  includes_auth_delegate?: boolean;
  next_action: string;
}

const TIERS: { id: Tier; label: string }[] = [
  { id: "L0_off", label: "Level 0: Off (default)" },
  { id: "L1_structural", label: "Level 1: Totals only, with no steps saved" },
  { id: "L2_local_semantic", label: "Level 2: Steps without their content, to find repeated work" },
];

const SCOPE_KINDS: { kind: ScopeKind; list: keyof ScopeLists }[] = [
  { kind: "app", list: "allowlist_apps" },
  { kind: "vdi", list: "allowlist_vdi_windows" },
  { kind: "origin", list: "allowed_origins" },
];

const WAITING: Record<string, string> = {
  org_policy: "Off: your organization's policy doesn't allow it now",
  discovery_off: "Off",
  shadow_mode_off: "Waiting: turn on Shadow mode above to start",
  paused: "Paused with Shadow mode",
};

const parseList = (raw: string) =>
  raw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);

function orgMessage(org: OrgPolicyState): string {
  if (org.state === "malformed")
    return "OpenAdapt can't read your organization's policy, so Discovery is off. Ask an admin to correct it.";
  if (org.state === "unavailable")
    return "OpenAdapt hasn't received your organization's policy yet, so Discovery stays off. Connect to the internet and open Settings again.";
  if (org.max_tier === "L0_off")
    return "Your organization's policy turns Discovery off. An admin can change this.";
  return "Your organization's policy limits these settings. Only what both you and the policy allow is observed.";
}

export function DiscoverySettingsCard({
  onRecord,
}: {
  /** Opens the recorder with this name filled in. */
  onRecord?: (title: string) => void;
} = {}) {
  const [policy, setPolicy] = useState<DiscoveryPolicyState | null>(null);
  const [unread, setUnread] = useState(false);
  const [tier, setTier] = useState<Tier>("L0_off");
  const [provider, setProvider] = useState("sso");
  const [client, setClient] = useState("");
  const [appsText, setAppsText] = useState("");
  const [vdiText, setVdiText] = useState("");
  const [originsText, setOriginsText] = useState("");
  const [candidates, setCandidates] = useState<ScopeCandidate[]>([]);
  const [busy, setBusy] = useState(false);
  const [probeMsg, setProbeMsg] = useState<string | null>(null);
  const [authProbeMsg, setAuthProbeMsg] = useState<string | null>(null);
  const [found, setFound] = useState<{ steps: number; counted: number; note?: string } | null>(
    null,
  );
  const [proposals, setProposals] = useState<DiscoveryProposal[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  /** Show saved settings. Only this replaces what a person has typed. */
  const show = useCallback((res: DiscoveryPolicyState) => {
    setPolicy(res);
    setUnread(false);
    setTier(res.tier);
    setProvider(res.vault_auth_provider || "sso");
    setClient(res.active_workspace_id ?? "default");
    setAppsText((res.allowlist_apps || []).join(", "));
    setVdiText((res.allowlist_vdi_windows || []).join(", "));
    setOriginsText((res.allowed_origins || []).join(", "));
  }, []);

  const readPolicy = useCallback(
    () => engineTry<DiscoveryPolicyState | null>(CMD.GET_DISCOVERY_POLICY, {}, null),
    [],
  );

  const readCandidates = useCallback(async () => {
    const res = await engineTry<{ candidates: ScopeCandidate[] } | null>(
      CMD.LIST_SCOPE_CANDIDATES,
      {},
      null,
    );
    if (res) setCandidates(res.candidates || []);
  }, []);

  useEffect(() => {
    void readPolicy().then((res) => (res ? show(res) : setUnread(true)));
    void readCandidates();
    // Shadow mode's switch and pause change whether Discovery runs. Take the
    // new state only, so nothing being typed is lost.
    const listening = onEngineEvent(EVT.SHADOW_STATE, () => {
      void readPolicy().then((res) => {
        if (res)
          setPolicy((old) =>
            old
              ? {
                  ...old,
                  background: res.background,
                  org_policy: res.org_policy,
                  effective: res.effective,
                }
              : old,
          );
      });
    }).catch(() => () => {});
    return () => void listening.then((stop) => stop());
  }, [readPolicy, readCandidates, show]);

  /** Run one action. Its message shows only when the engine said it worked. */
  async function run(failed: string, action: () => Promise<string | null | void>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const done = await action();
      if (done) setNotice(done);
    } catch (err) {
      setError(`${failed}: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function ask<T extends object>(
    cmd: Parameters<typeof engineInvoke>[0],
    args: Record<string, unknown>,
  ): Promise<T & Reply> {
    const res = await engineInvoke<T & Reply>(cmd, args);
    if (!res.ok) throw new Error(res.error || "OpenAdapt refused the change.");
    return res;
  }

  const savePolicy = () =>
    run("Discovery settings weren't saved", async () => {
      show(
        await ask<DiscoveryPolicyState>(CMD.SET_DISCOVERY_POLICY, {
          tier,
          allowlist_apps: parseList(appsText),
          allowlist_vdi_windows: parseList(vdiText),
          allowed_origins: parseList(originsText),
          vault_auth_provider: provider,
          active_workspace_id: client,
        }),
      );
      return "Saved Discovery settings.";
    });

  const decide = (c: ScopeCandidate, approve: boolean) =>
    run(approve ? `${c.value} wasn't approved` : `${c.value} wasn't excluded`, async () => {
      await ask(approve ? CMD.APPROVE_SCOPE_CANDIDATE : CMD.DENY_SCOPE_CANDIDATE, { key: c.key });
      const [res] = await Promise.all([readPolicy(), readCandidates()]);
      if (res) setPolicy(res);
      return approve
        ? `Approved ${c.value} for client ${c.workspace_id ?? "default"}.`
        : `Excluded ${c.value}.`;
    });

  const revoke = (workspace: string, kind: ScopeKind, value: string) =>
    run(`${value} wasn't removed`, async () => {
      setPolicy(
        await ask<DiscoveryPolicyState>(CMD.REVOKE_SCOPE_APPROVAL, {
          workspace_id: workspace,
          kind,
          value,
        }),
      );
      return `Removed ${value} for client ${workspace}.`;
    });

  const runAuthProbe = () =>
    run("The sign-in check failed", async () => {
      const res = await engineInvoke<{ ready: boolean; message?: string; error?: string }>(
        CMD.PROBE_AUTH_PROVIDER,
        { provider },
      );
      setAuthProbeMsg(
        `${res.ready ? "Ready for you to sign in: " : "Not available: "}${res.message ?? res.error ?? ""}`,
      );
    });

  const runProbe = () =>
    run("The remote desktop check failed", async () => {
      const res = await engineInvoke<{ ok: boolean; capturable: boolean; advice: string }>(
        CMD.PROBE_VDI_CAPTURE,
        {},
      );
      setProbeMsg(
        !res.ok
          ? res.advice
          : `${res.capturable ? "Capture works: " : "Capture doesn't work: "}${res.advice}`,
      );
    });

  const inspectAndMine = () =>
    run("The Discovery log couldn't be read", async () => {
      const [ev, mined] = await Promise.all([
        ask<{ total: number; counted?: number }>(CMD.LIST_DISCOVERY_EVENTS, { limit: 100 }),
        ask<{ proposals: DiscoveryProposal[]; note?: string }>(CMD.MINE_DISCOVERY_WORKFLOWS, {}),
        readCandidates(),
      ]);
      setFound({ steps: ev.total ?? 0, counted: ev.counted ?? 0, note: mined.note });
      setProposals(mined.proposals || []);
    });

  const purgeLog = () =>
    run("Nothing was confirmed erased", async () => {
      await ask(CMD.PURGE_DISCOVERY_LOG, {});
      setFound(null);
      setProposals([]);
      setCandidates([]);
      return "Erased Discovery's steps, totals and pending list, and Shadow mode's buffer. New steps get a new key.";
    });

  const org = policy?.org_policy;
  const limited = org?.enforced === true;
  // The organization leaves nothing to choose.
  const locked = limited && (org.fail_closed || org.max_tier === "L0_off");
  const maxTier = limited ? TIERS.findIndex((t) => t.id === org.max_tier) : TIERS.length - 1;
  const background = policy?.background;
  const approvals = Object.entries(policy?.workspace_scopes ?? {}).flatMap(([workspace, lists]) =>
    SCOPE_KINDS.flatMap(({ kind, list }) =>
      (lists[list] ?? []).map((value) => ({ workspace, kind, value })),
    ),
  );
  const limitHint = (name: keyof ScopeLists) =>
    limited && !locked && org.narrowed.includes(name)
      ? ` With your organization's policy, this leaves: ${policy?.effective?.[name].join(", ") || "none"}.`
      : "";

  return (
    <Card>
      <CardHead
        title="Discovery"
        sub="Off by default. Counts or records the steps you repeat in the apps, sites and remote desktop windows you approve, so you can choose what to record as a workflow. Shadow mode does the observing, so pausing or turning it off also stops Discovery."
      />
      <div className="field">
        <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
          {background && (
            <Pill tone={background.observing ? "run" : "neutral"}>
              {background.observing
                ? "Observing"
                : (WAITING[background.waiting_for ?? ""] ?? "Not observing")}
            </Pill>
          )}
          {limited && (
            <Pill tone={org.fail_closed ? "warn" : "neutral"}>
              {locked ? "Read-only: set by your organization" : "Limited by your organization"}
            </Pill>
          )}
        </div>
        {limited && <Callout tone={org.fail_closed ? "warn" : "info"}>{orgMessage(org)}</Callout>}
        {unread && (
          <Callout tone="warn">
            OpenAdapt couldn't read the Discovery settings, so they can't be changed now.
          </Callout>
        )}
        <p className="hint">
          While Discovery is on, OpenAdapt also reads the active window's title in memory to spot
          sign-in, private and other blocked screens. It never saves the title, and Shadow mode
          never receives it. It never saves screenshots, typed text or field values.
        </p>
        <fieldset
          disabled={busy || locked || policy === null}
          style={{ border: 0, margin: 0, padding: 0, minWidth: 0 }}
        >
          <Field label="Discovery level" htmlFor="disc-tier">
            <select
              id="disc-tier"
              className="input"
              value={tier}
              onChange={(e) => setTier(e.target.value as Tier)}
            >
              {TIERS.map((t, i) => (
                <option key={t.id} value={t.id} disabled={i > maxTier}>
                  {t.label}
                  {i > maxTier ? " (not allowed by your organization)" : ""}
                </option>
              ))}
            </select>
          </Field>
          <Field
            label="Client you're working for"
            hint="Steps and new approvals belong to this client. Change it when you switch clients."
            htmlFor="disc-client"
          >
            <input
              id="disc-client"
              className="input"
              value={client}
              onChange={(e) => setClient(e.target.value)}
              spellCheck={false}
            />
          </Field>
          <Field
            label="Approved work apps"
            hint={`App names, separated by commas. These apply to every client.${limitHint("allowlist_apps")}`}
            htmlFor="disc-allowlist"
          >
            <input
              id="disc-allowlist"
              className="input"
              value={appsText}
              onChange={(e) => setAppsText(e.target.value)}
              spellCheck={false}
            />
          </Field>
          <Field
            label="Approved remote desktop windows"
            hint={`The remote desktop app on this computer, such as Windows App, mstsc or Citrix.${limitHint("allowlist_vdi_windows")}`}
            htmlFor="disc-vdi-allowlist"
          >
            <input
              id="disc-vdi-allowlist"
              className="input"
              value={vdiText}
              onChange={(e) => setVdiText(e.target.value)}
              spellCheck={false}
            />
          </Field>
          <Field
            label="Approved work sites"
            hint={`Domains, separated by commas. Background observation can't see which site a browser shows, so it skips browser steps today. Health portal, banking and HR sites need their exact address here.${limitHint("allowed_origins")}`}
            htmlFor="disc-origins"
          >
            <input
              id="disc-origins"
              className="input"
              value={originsText}
              onChange={(e) => setOriginsText(e.target.value)}
              placeholder="erp.example.com, *.helpdesk.example"
              spellCheck={false}
            />
          </Field>
          <Field
            label="How you sign in"
            hint="At a sign-in step OpenAdapt stops and asks you to sign in yourself. This choice only changes the instructions. OpenAdapt doesn't read your password."
            htmlFor="disc-vault-provider"
          >
            <select
              id="disc-vault-provider"
              className="input"
              value={provider}
              onChange={(e) => setProvider(e.target.value)}
            >
              <option value="sso">Company sign-in (SSO)</option>
              <option value="1password">1Password</option>
              <option value="bitwarden">Bitwarden</option>
              <option value="wincred">Windows Credential Manager</option>
              <option value="keychain">macOS Keychain</option>
              <option value="passkey">Passkey</option>
              <option value="human_handoff">I sign in another way</option>
            </select>
          </Field>
        </fieldset>
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <Button size="sm" disabled={busy || locked || policy === null} onClick={savePolicy}>
            Save Discovery settings
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={runAuthProbe}>
            Check sign-in method
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={runProbe}>
            Check remote desktop capture
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={inspectAndMine}>
            Look for repeated work
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={purgeLog}>
            Erase Discovery and Shadow data
          </Button>
        </div>
        {candidates.length > 0 && (
          <div style={{ fontSize: 12 }}>
            <strong>Seen but not approved:</strong>
            <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
              {candidates.map((c) => (
                <li key={c.key} style={{ marginBottom: 4 }}>
                  <code>{c.value}</code> (client {c.workspace_id ?? "default"}, seen {c.seen_count}x){" "}
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Approve ${c.value} for client ${c.workspace_id ?? "default"}`}
                    disabled={busy || locked}
                    onClick={() => decide(c, true)}
                  >
                    Approve
                  </Button>{" "}
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Exclude ${c.value} for client ${c.workspace_id ?? "default"}`}
                    disabled={busy}
                    onClick={() => decide(c, false)}
                  >
                    Exclude
                  </Button>
                </li>
              ))}
            </ul>
          </div>
        )}
        {approvals.length > 0 && (
          <div style={{ fontSize: 12 }}>
            <strong>Approved for one client:</strong>
            <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
              {approvals.map((a) => (
                <li key={`${a.workspace}:${a.kind}:${a.value}`} style={{ marginBottom: 4 }}>
                  <code>{a.value}</code> (client {a.workspace}){" "}
                  <Button
                    size="sm"
                    variant="ghost"
                    aria-label={`Remove ${a.value} for client ${a.workspace}`}
                    disabled={busy}
                    onClick={() => revoke(a.workspace, a.kind, a.value)}
                  >
                    Remove
                  </Button>
                </li>
              ))}
            </ul>
          </div>
        )}
        {authProbeMsg && <Callout tone="info">{authProbeMsg}</Callout>}
        {probeMsg && <Callout tone="info">{probeMsg}</Callout>}
        {found && (
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            <Pill>Steps kept: {found.steps}</Pill>
            <Pill>Steps counted: {found.counted}</Pill>
            <Pill>Repeated workflows found: {proposals.length}</Pill>
            {found.note && <span className="hint">{found.note}</span>}
          </div>
        )}
        {proposals.length > 0 && (
          <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12 }}>
            {proposals.map((p) => (
              <li key={p.title} style={{ marginBottom: 6 }}>
                <strong>{p.suggested_title ?? p.title}</strong> (client {p.client_id ?? "default"},{" "}
                {p.occurrences}x)
                {p.includes_auth_delegate && (
                  <>
                    {" "}
                    <Pill>Includes a sign-in you do yourself</Pill>
                  </>
                )}
                <div className="hint">{p.next_action}</div>
                {onRecord && (
                  <Button size="sm" onClick={() => onRecord(p.suggested_title ?? p.title)}>
                    Record this workflow
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
        {error && <Callout tone="crit">{error}</Callout>}
        {notice && <Callout tone="info">{notice}</Callout>}
      </div>
    </Card>
  );
}
