// Settings card for v2 Context-Scoped Discovery, Universal Sensitivity Gate & Vault-Delegated Auth.
import { useEffect, useState } from "react";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { Button, Callout, Card, CardHead, Field, Pill } from "./primitives";

interface DiscoveryPolicyState {
  tier: string;
  allowlist_apps: string[];
  allowlist_vdi_windows: string[];
  allowed_origins: string[];
  vault_auth_provider: string;
  min_repeats: number;
}

interface ScopeCandidate {
  key: string;
  kind: string;
  value: string;
  client_id: string;
  seen_count: number;
}

interface DiscoveryProposal {
  client_id?: string;
  title: string;
  occurrences: number;
  dataflow_edges: string[];
  includes_auth_delegate?: boolean;
  next_action: string;
}

const DEFAULT_POLICY: DiscoveryPolicyState = {
  tier: "L0_off",
  allowlist_apps: ["WindowsApp", "msrdc", "mstsc", "Citrix", "ConnectWise"],
  allowlist_vdi_windows: ["WindowsApp", "msrdc", "mstsc", "Citrix"],
  allowed_origins: [],
  vault_auth_provider: "sso",
  min_repeats: 3,
};

export function DiscoverySettingsCard() {
  const [policy, setPolicy] = useState<DiscoveryPolicyState>(DEFAULT_POLICY);
  const [appsText, setAppsText] = useState(DEFAULT_POLICY.allowlist_apps.join(", "));
  const [vdiText, setVdiText] = useState(DEFAULT_POLICY.allowlist_vdi_windows.join(", "));
  const [originsText, setOriginsText] = useState("");
  const [candidates, setCandidates] = useState<ScopeCandidate[]>([]);
  const [busy, setBusy] = useState(false);
  const [probeMsg, setProbeMsg] = useState<string | null>(null);
  const [authProbeMsg, setAuthProbeMsg] = useState<string | null>(null);
  const [eventsCount, setEventsCount] = useState<number | null>(null);
  const [proposals, setProposals] = useState<DiscoveryProposal[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void engineTry<DiscoveryPolicyState>(
      CMD.GET_DISCOVERY_POLICY,
      {},
      DEFAULT_POLICY,
    ).then((res) => {
      setPolicy(res);
      setAppsText((res.allowlist_apps || []).join(", "));
      setVdiText((res.allowlist_vdi_windows || []).join(", "));
      setOriginsText((res.allowed_origins || []).join(", "));
    });
    void engineTry<{ candidates: ScopeCandidate[] }>(
      CMD.LIST_SCOPE_CANDIDATES,
      {},
      { candidates: [] },
    ).then((res) => setCandidates(res.candidates || []));
  }, []);

  async function savePolicy() {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const parseList = (raw: string) =>
        raw
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
      const res = await engineInvoke<
        DiscoveryPolicyState & { ok: boolean; error?: string }
      >(CMD.SET_DISCOVERY_POLICY, {
        tier: policy.tier,
        allowlist_apps: parseList(appsText),
        allowlist_vdi_windows: parseList(vdiText),
        allowed_origins: parseList(originsText),
        vault_auth_provider: policy.vault_auth_provider,
        min_repeats: policy.min_repeats,
      });
      if (!res.ok) {
        setError(res.error || "Could not save discovery settings.");
        return;
      }
      setPolicy(res);
      setAppsText((res.allowlist_apps || []).join(", "));
      setVdiText((res.allowlist_vdi_windows || []).join(", "));
      setOriginsText((res.allowed_origins || []).join(", "));
      setNotice("Saved discovery settings.");
    } catch (err) {
      setError(`Could not save discovery settings: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function handleCandidate(key: string, approve: boolean) {
    setBusy(true);
    setError(null);
    try {
      await engineInvoke<{ ok: boolean }>(
        approve ? CMD.APPROVE_SCOPE_CANDIDATE : CMD.DENY_SCOPE_CANDIDATE,
        { key },
      );
      const [pol, cands] = await Promise.all([
        engineTry<DiscoveryPolicyState>(CMD.GET_DISCOVERY_POLICY, {}, DEFAULT_POLICY),
        engineTry<{ candidates: ScopeCandidate[] }>(
          CMD.LIST_SCOPE_CANDIDATES,
          {},
          { candidates: [] },
        ),
      ]);
      setPolicy(pol);
      setAppsText((pol.allowlist_apps || []).join(", "));
      setVdiText((pol.allowlist_vdi_windows || []).join(", "));
      setOriginsText((pol.allowed_origins || []).join(", "));
      setCandidates(cands.candidates || []);
      setNotice(approve ? `Approved ${key}.` : `Excluded ${key}.`);
    } catch (err) {
      setError(`Could not update scope candidate: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function runAuthProbe() {
    setBusy(true);
    setError(null);
    try {
      const res = await engineInvoke<{
        ok: boolean;
        ready: boolean;
        message: string;
      }>(CMD.PROBE_AUTH_PROVIDER, { provider: policy.vault_auth_provider });
      setAuthProbeMsg(
        `${res.ready ? "Provider ready: " : "Provider unavailable: "}${res.message}`,
      );
    } catch (err) {
      setError(`Sign-in provider check failed: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function runProbe() {
    setBusy(true);
    setError(null);
    try {
      const res = await engineInvoke<{
        ok: boolean;
        capturable: boolean;
        advice: string;
      }>(CMD.PROBE_VDI_CAPTURE, {});
      setProbeMsg(
        `${res.capturable ? "Capture available: " : "Capture blocked: "}${res.advice}`,
      );
    } catch (err) {
      setError(`VDI capture check failed: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function inspectAndMine() {
    setBusy(true);
    setError(null);
    try {
      const [ev, mined, cands] = await Promise.all([
        engineInvoke<{ ok: boolean; total: number }>(CMD.LIST_DISCOVERY_EVENTS, {
          limit: 100,
        }),
        engineInvoke<{ ok: boolean; proposals: DiscoveryProposal[] }>(
          CMD.MINE_DISCOVERY_WORKFLOWS,
          {},
        ),
        engineTry<{ candidates: ScopeCandidate[] }>(
          CMD.LIST_SCOPE_CANDIDATES,
          {},
          { candidates: [] },
        ),
      ]);
      setEventsCount(ev.total ?? 0);
      setProposals(mined.proposals || []);
      setCandidates(cands.candidates || []);
    } catch (err) {
      setError(`Could not inspect local discovery log: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  async function purgeLog() {
    setBusy(true);
    setError(null);
    try {
      await engineInvoke<{ ok: boolean }>(CMD.PURGE_DISCOVERY_LOG, {});
      setEventsCount(0);
      setProposals([]);
      setNotice("Erased local discovery log and rotated ephemeral RAM key.");
    } catch (err) {
      setError(`Could not purge local log: ${String(err)}`);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card>
      <CardHead
        title="Continuous discovery (context scope and vault sign-in)"
        sub="Off by default. Scoped by approved work app, browser work profile and site domain, and remote desktop window. Skips passwords, MFA, payment cards, keys, and private screens; saves opaque structural step IDs only (never screenshots, keystroke logs, raw window titles, or field values)."
      />
      <div className="field">
        <Field label="Discovery level" htmlFor="disc-tier">
          <select
            id="disc-tier"
            className="input"
            value={policy.tier}
            onChange={(e) => setPolicy({ ...policy, tier: e.target.value })}
          >
            <option value="L0_off">Level 0: Off (default)</option>
            <option value="L1_structural">
              Level 1: Structural activity counts only
            </option>
            <option value="L2_local_semantic">
              Level 2: Closed-schema structural steps and outside-VDI discovery
            </option>
          </select>
        </Field>
        <Field
          label="Approved native work apps"
          hint="Exact app names (comma-separated). Browsers also require an approved site domain below."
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
          label="Approved remote desktop windows (VDI)"
          hint="Enforced separately per client session (e.g. WindowsApp, msrdc, mstsc, Citrix)."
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
          label="Approved browser work domains"
          hint="Comma-separated domains or wildcards (e.g. *.connectwise.com, entra.microsoft.com). Personal profiles and unlisted tabs stay excluded."
          htmlFor="disc-origins"
        >
          <input
            id="disc-origins"
            className="input"
            value={originsText}
            onChange={(e) => setOriginsText(e.target.value)}
            placeholder="*.connectwise.com, entra.microsoft.com"
            spellCheck={false}
          />
        </Field>
        <Field
          label="Portal sign-in handoff provider"
          hint="When a workflow hits a login screen, OpenAdapt pauses capture and hands sign-in to this provider without storing credentials."
          htmlFor="disc-vault-provider"
        >
          <select
            id="disc-vault-provider"
            className="input"
            value={policy.vault_auth_provider}
            onChange={(e) =>
              setPolicy({ ...policy, vault_auth_provider: e.target.value })
            }
          >
            <option value="sso">Company SSO</option>
            <option value="1password">1Password</option>
            <option value="bitwarden">Bitwarden</option>
            <option value="wincred">Windows Credential Manager</option>
            <option value="keychain">macOS Keychain</option>
            <option value="passkey">Passkey / WebAuthn</option>
            <option value="human_handoff">Manual human sign-in</option>
          </select>
        </Field>
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <Button size="sm" disabled={busy} onClick={savePolicy}>
            Save discovery policy
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={runAuthProbe}>
            Test sign-in provider
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={runProbe}>
            Check VDI capture
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={inspectAndMine}>
            Inspect log and proposals
          </Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={purgeLog}>
            Purge local log
          </Button>
        </div>
        {candidates.length > 0 && (
          <div style={{ fontSize: 12 }}>
            <strong>Pending work sites/apps (1-click approval):</strong>
            <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
              {candidates.map((c) => (
                <li key={c.key} style={{ marginBottom: 4 }}>
                  <code>{c.value}</code> ({c.kind}, seen {c.seen_count}x){" "}
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={busy}
                    onClick={() => handleCandidate(c.key, true)}
                  >
                    Approve
                  </Button>{" "}
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={busy}
                    onClick={() => handleCandidate(c.key, false)}
                  >
                    Exclude
                  </Button>
                </li>
              ))}
            </ul>
          </div>
        )}
        {authProbeMsg && <Callout tone="info">{authProbeMsg}</Callout>}
        {probeMsg && <Callout tone="info">{probeMsg}</Callout>}
        {eventsCount !== null && (
          <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
            <Pill tone="neutral">Local structural events: {eventsCount}</Pill>
            <Pill tone="ok">Proposed workflows: {proposals.length}</Pill>
          </div>
        )}
        {proposals.length > 0 && (
          <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12 }}>
            {proposals.map((p) => (
              <li key={p.title}>
                <strong>{p.title}</strong> ({p.occurrences}x)
                {p.includes_auth_delegate && (
                  <>
                    {" "}
                    <Pill tone="ok">Includes sign-in handoff</Pill>
                  </>
                )}
                : {p.next_action}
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
