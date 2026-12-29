import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DiscoverySettingsCard } from "./DiscoverySettingsCard";

const invokeMock = vi.fn();

vi.mock("../lib/engine", () => ({
  CMD: {
    GET_DISCOVERY_POLICY: "get_discovery_policy",
    SET_DISCOVERY_POLICY: "set_discovery_policy",
    PROBE_VDI_CAPTURE: "probe_vdi_capture",
    LIST_DISCOVERY_EVENTS: "list_discovery_events",
    MINE_DISCOVERY_WORKFLOWS: "mine_discovery_workflows",
    PURGE_DISCOVERY_LOG: "purge_discovery_log",
  },
  engineTry: (cmd: string, args: unknown, fallback: unknown) =>
    invokeMock(cmd, args).catch(() => fallback),
  engineInvoke: (cmd: string, args: unknown) => invokeMock(cmd, args),
}));

describe("DiscoverySettingsCard", () => {
  it("saves L2 policy, checks VDI capture, and lists mined proposals", async () => {
    invokeMock.mockImplementation(async (cmd: string) => {
      if (cmd === "get_discovery_policy") {
        return {
          ok: true,
          tier: "L0_off",
          allowlist_apps: ["WindowsApp", "ConnectWise"],
          allowlist_vdi_windows: ["WindowsApp"],
          min_repeats: 3,
        };
      }
      if (cmd === "set_discovery_policy") {
        return {
          ok: true,
          tier: "L2_local_semantic",
          allowlist_apps: ["WindowsApp", "ConnectWise"],
          allowlist_vdi_windows: ["WindowsApp"],
          min_repeats: 3,
        };
      }
      if (cmd === "probe_vdi_capture") {
        return { ok: true, capturable: true, advice: "Host-side VDI capture is available." };
      }
      if (cmd === "list_discovery_events") {
        return { ok: true, total: 9, events: [] };
      }
      if (cmd === "mine_discovery_workflows") {
        return {
          ok: true,
          proposals: [
            {
              title: "ConnectWise:TicketDetail:click:open_ticket -> EntraID:AuthMethods:click:require_mfa_reregister",
              occurrences: 4,
              dataflow_edges: [],
              next_action: "Run once more to confirm and save as a verified workflow.",
            },
          ],
        };
      }
      return { ok: true };
    });

    render(<DiscoverySettingsCard />);
    fireEvent.change(screen.getByLabelText("Discovery level"), {
      target: { value: "L2_local_semantic" },
    });
    fireEvent.click(screen.getByText("Save discovery policy"));
    expect(await screen.findByText("Saved discovery settings.")).toBeTruthy();

    fireEvent.click(screen.getByText("Check VDI capture"));
    expect(await screen.findByText(/Capture available/)).toBeTruthy();

    fireEvent.click(screen.getByText("Inspect log and proposals"));
    expect(await screen.findByText(/Local structural events: 9/)).toBeTruthy();
    expect(await screen.findByText(/Run once more to confirm/)).toBeTruthy();
  });
});
