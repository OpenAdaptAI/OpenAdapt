// Settings card for Allowlist-First + RAM-Only Semantic & Outside-VDI Discovery.
import { useEffect, useState } from "react";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { Button, Callout, Card, CardHead, Field, Pill } from "./primitives";

interface DiscoveryPolicyState {
  tier: string;
  allowlist_apps: string[];
  allowlist_vdi_windows: string[];
  min_repeats: number;
}

interface DiscoveryProposal {
  title: string;
  occurrences: number;
  dataflow_edges: string[];
  next_action: string;
}

const DEFAULT_POLICY: DiscoveryPolicyState = {
  tier: "L0_off",
  allowlist_apps: ["WindowsApp", "msrdc", "mstsc", "Citrix", "ConnectWise"],
  allowlist_vdi_windows: ["WindowsApp", "msrdc", "mstsc", "Citrix"],
  min_repeats: 3,
};

export function DiscoverySettingsCard() {
  const [policy, setPolicy] = useState<DiscoveryPolicyState>(DEFAULT_POLICY);
  const [appsText, setAppsText] = useState(DEFAULT_POLICY.allowlist_apps.join(", "));
  const [busy, setBusy] = useState(false);
  const [probeMsg, setProbeMsg] = useState<string | null>(null);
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
    });
  }, []);

  async function savePolicy() {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const apps = appsText
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await engineInvoke<
        DiscoveryPolicyState & { ok: boolean; error?: string }
      >(CMD.SET_DISCOVERY_POLICY, {
        tier: policy.tier,
        allowlist_apps: apps,
        min_repeats: policy.min_repeats,
      });
      if (!res.ok) {
        setError(res.error || "Could not save discovery settings.");
        return;
      }
      setPolicy(res);
      setNotice("Saved discovery settings.");
    } catch (err) {
      setError(`Could not save discovery settings: ${String(err)}`);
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
      const [ev, mined] = await Promise.all([
        engineInvoke<{ ok: boolean; total: number }>(CMD.LIST_DISCOVERY_EVENTS, {
          limit: 100,
        }),
        engineInvoke<{ ok: boolean; proposals: DiscoveryProposal[] }>(
          CMD.MINE_DISCOVERY_WORKFLOWS,
          {},
        ),
      ]);
      setEventsCount(ev.total ?? 0);
      setProposals(mined.proposals || []);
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
        title="Continuous discovery (allowlist and local templates)"
        sub="Off by default. Processes approved apps and remote desktop windows in memory to save structural templates only, never raw screenshots, keystroke logs, or field values."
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
              Level 2: Local semantic templates and outside-VDI screen discovery
            </option>
          </select>
        </Field>
        <Field
          label="Approved work apps and VDI windows (allowlist)"
          hint="Comma-separated names. Everything outside this list is ignored."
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
        <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
          <Button size="sm" disabled={busy} onClick={savePolicy}>
            Save discovery policy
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
                <strong>{p.title}</strong> ({p.occurrences}x) — {p.next_action}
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
