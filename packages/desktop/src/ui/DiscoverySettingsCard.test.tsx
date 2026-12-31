import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DiscoverySettingsCard } from "./DiscoverySettingsCard";

const h = vi.hoisted(() => ({
  replies: {} as Record<string, unknown>,
  calls: [] as { cmd: string; args: Record<string, unknown> }[],
  listeners: [] as (() => void)[],
}));

vi.mock("../lib/engine", async (original) => {
  const real = await original<typeof import("../lib/engine")>();
  const invoke = async (cmd: string, args: Record<string, unknown> = {}) => {
    h.calls.push({ cmd, args });
    const reply = h.replies[cmd];
    if (reply instanceof Error) throw reply;
    if (reply === undefined) throw new Error(`unexpected command ${cmd}`);
    return typeof reply === "function" ? reply(args) : reply;
  };
  return {
    ...real,
    engineInvoke: invoke,
    engineTry: (cmd: string, args: Record<string, unknown>, fallback: unknown) =>
      invoke(cmd, args).catch(() => fallback),
    onEngineEvent: async (_name: string, handler: () => void) => {
      h.listeners.push(handler);
      return () => {};
    },
  };
});

const NO_ORG = {
  state: "none",
  source: "none",
  enforced: false,
  fail_closed: false,
  narrowed: [],
  max_tier: "L2_local_semantic",
};
const LISTS = {
  allowlist_apps: ["billing"],
  allowlist_vdi_windows: ["Windows App"],
  allowed_origins: ["erp.example.com"],
};
const POLICY = {
  ok: true,
  tier: "L0_off",
  ...LISTS,
  vault_auth_provider: "sso",
  min_repeats: 3,
  active_workspace_id: "client-a",
  workspace_scopes: {},
  effective: { tier: "L0_off", ...LISTS, vault_auth_provider: "sso" },
  org_policy: NO_ORG,
  background: { level: "L0_off", observing: false, waiting_for: "discovery_off" },
};
const PENDING = { key: "client-a:app:notion", kind: "app", value: "notion", workspace_id: "client-a", seen_count: 4 };

const level = () => screen.getByLabelText<HTMLSelectElement>("Discovery level");
const sent = (cmd: string) => h.calls.filter((c) => c.cmd === cmd);

async function show(policy: object = POLICY, props = {}) {
  h.replies.get_discovery_policy = policy;
  render(<DiscoverySettingsCard {...props} />);
  await waitFor(() =>
    expect(screen.getByLabelText<HTMLInputElement>("Approved work apps").value).toBe("billing"),
  );
}

beforeEach(() => {
  h.replies = { list_scope_candidates: { ok: true, candidates: [] } };
  h.calls = [];
  h.listeners = [];
});
afterEach(cleanup);

describe("DiscoverySettingsCard", () => {
  it("saves the level, the lists and the client", async () => {
    await show();
    h.replies.set_discovery_policy = (args: object) => ({ ...POLICY, ...args });
    fireEvent.change(level(), { target: { value: "L2_local_semantic" } });
    fireEvent.change(screen.getByLabelText("Client you're working for"), {
      target: { value: "Client B" },
    });
    fireEvent.click(screen.getByText("Save Discovery settings"));
    expect(await screen.findByText("Saved Discovery settings.")).toBeTruthy();
    expect(sent("set_discovery_policy")[0].args).toMatchObject({
      tier: "L2_local_semantic",
      active_workspace_id: "Client B",
      ...LISTS,
    });
  });

  it("describes Level 1 as totals and says window titles are read", async () => {
    await show();
    expect(screen.getByText(/Level 1: Totals only, with no steps saved/)).toBeTruthy();
    expect(screen.getByText(/reads the active window's title in memory/)).toBeTruthy();
  });

  it("can't save over settings it couldn't read", async () => {
    h.replies.get_discovery_policy = new Error("engine stopped");
    render(<DiscoverySettingsCard />);
    expect(await screen.findByText(/couldn't read the Discovery settings/)).toBeTruthy();
    expect(screen.getByText<HTMLButtonElement>("Save Discovery settings").disabled).toBe(true);
  });

  it("shows the organization's limits and what they leave", async () => {
    await show({
      ...POLICY,
      effective: { ...POLICY.effective, allowed_origins: [] },
      org_policy: {
        ...NO_ORG,
        state: "active",
        enforced: true,
        source: "cloud",
        narrowed: ["allowed_origins"],
        max_tier: "L1_structural",
      },
    });
    expect(screen.getByText("Limited by your organization")).toBeTruthy();
    expect(screen.getByText(/this leaves: none/)).toBeTruthy();
    expect([...level().options].map((o) => o.disabled)).toEqual([false, false, true]);
    expect(screen.getByText<HTMLButtonElement>("Save Discovery settings").disabled).toBe(false);
  });

  it.each([
    ["active", false, /turns Discovery off/],
    ["malformed", true, /can't read your organization's policy/],
    ["unavailable", true, /hasn't received your organization's policy/],
  ])("is read-only when the policy is %s and allows nothing", async (state, closed, text) => {
    h.replies.list_scope_candidates = { ok: true, candidates: [PENDING] };
    await show({
      ...POLICY,
      org_policy: { ...NO_ORG, state, enforced: true, fail_closed: closed, max_tier: "L0_off" },
    });
    expect(screen.getByText("Read-only: set by your organization")).toBeTruthy();
    expect(screen.getByText(text)).toBeTruthy();
    expect(level().closest("fieldset")?.disabled).toBe(true);
    expect(screen.getByText<HTMLButtonElement>("Save Discovery settings").disabled).toBe(true);
    const approve = await screen.findByRole<HTMLButtonElement>("button", { name: /Approve notion/ });
    expect(approve.disabled).toBe(true);
  });

  it("reports an approval only after the engine accepts it", async () => {
    h.replies.list_scope_candidates = { ok: true, candidates: [PENDING] };
    h.replies.approve_scope_candidate = { ok: false, error: "Your organization's policy doesn't include notion." };
    await show();
    fireEvent.click(await screen.findByRole("button", { name: "Approve notion for client client-a" }));
    expect(await screen.findByText(/wasn't approved.*doesn't include notion/)).toBeTruthy();
    expect(screen.queryByText(/Approved notion/)).toBeNull();

    h.replies.approve_scope_candidate = { ok: true };
    h.replies.list_scope_candidates = { ok: true, candidates: [] };
    h.replies.get_discovery_policy = {
      ...POLICY,
      workspace_scopes: { "client-a": { allowlist_apps: ["notion"] } },
    };
    fireEvent.click(screen.getByRole("button", { name: "Approve notion for client client-a" }));
    expect(await screen.findByText("Approved notion for client client-a.")).toBeTruthy();
    expect(sent("approve_scope_candidate")[1].args).toEqual({ key: PENDING.key });

    h.replies.revoke_scope_approval = POLICY;
    fireEvent.click(screen.getByRole("button", { name: "Remove notion for client client-a" }));
    expect(await screen.findByText("Removed notion for client client-a.")).toBeTruthy();
    expect(sent("revoke_scope_approval")[0].args).toEqual({
      workspace_id: "client-a",
      kind: "app",
      value: "notion",
    });
    expect(screen.queryByText("Approved for one client:")).toBeNull();
  });

  it.each([
    [{ observing: true, waiting_for: null }, "Observing"],
    [{ observing: false, waiting_for: "shadow_mode_off" }, "Waiting: turn on Shadow mode above to start"],
    [{ observing: false, waiting_for: "paused" }, "Paused with Shadow mode"],
  ])("says whether it observes: %o", async (background, text) => {
    await show({ ...POLICY, background: { level: "L2_local_semantic", ...background } });
    expect(screen.getByText(text)).toBeTruthy();
  });

  it("follows Shadow mode without losing what is being typed", async () => {
    await show();
    const apps = screen.getByLabelText<HTMLInputElement>("Approved work apps");
    fireEvent.change(apps, { target: { value: "billing, pay" } });
    h.replies.get_discovery_policy = {
      ...POLICY,
      background: { level: "L2_local_semantic", observing: false, waiting_for: "paused" },
    };
    h.listeners.forEach((fire) => fire());
    expect(await screen.findByText("Paused with Shadow mode")).toBeTruthy();
    expect(apps.value).toBe("billing, pay");
  });

  it("doesn't call a missing remote desktop window a blocked one", async () => {
    await show();
    h.replies.probe_vdi_capture = {
      ok: false,
      capturable: false,
      advice: "No approved remote desktop window is open.",
    };
    fireEvent.click(screen.getByText("Check remote desktop capture"));
    expect(await screen.findByText("No approved remote desktop window is open.")).toBeTruthy();
  });

  it("opens the recorder with the found workflow's name", async () => {
    const onRecord = vi.fn();
    await show(POLICY, { onRecord });
    h.replies.list_discovery_events = { ok: true, total: 9, counted: 12, events: [] };
    h.replies.mine_discovery_workflows = {
      ok: true,
      proposals: [
        {
          client_id: "client-a",
          title: "[client-a] billing:screen_x",
          suggested_title: "Repeated workflow in billing",
          occurrences: 4,
          next_action: "Record it once.",
        },
      ],
    };
    fireEvent.click(screen.getByText("Look for repeated work"));
    expect(await screen.findByText("Steps kept: 9")).toBeTruthy();
    fireEvent.click(screen.getByText("Record this workflow"));
    expect(onRecord).toHaveBeenCalledWith("Repeated workflow in billing");

    h.replies.purge_discovery_log = { ok: false, error: "busy" };
    fireEvent.click(screen.getByText("Erase Discovery and Shadow data"));
    expect(await screen.findByText(/Nothing was confirmed erased: busy/)).toBeTruthy();
    h.replies.purge_discovery_log = { ok: true };
    fireEvent.click(screen.getByText("Erase Discovery and Shadow data"));
    expect(await screen.findByText(/Erased Discovery's steps/)).toBeTruthy();
    expect(screen.queryByText("Record this workflow")).toBeNull();
  });
});
