import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { TicketWorkbenchPanel } from "./TicketWorkbenchPanel";

const invokeMock = vi.fn();

vi.mock("../lib/engine", () => ({
  CMD: {
    LIST_MSP_CLIENTS: "list_msp_clients",
    SEED_SYNTHETIC_TICKET_SANDBOX: "seed_synthetic_ticket_sandbox",
    DRAFT_TICKET_RESPONSE: "draft_ticket_response",
    APPROVE_TICKET_DRAFT: "approve_ticket_draft",
    EXPORT_MSP_MONTHLY_REPORT: "export_msp_monthly_report",
  },
  engineTry: (cmd: string, args: unknown, fallback: unknown) =>
    invokeMock(cmd, args).catch(() => fallback),
  engineInvoke: (cmd: string, args: unknown) => invokeMock(cmd, args),
}));

describe("TicketWorkbenchPanel", () => {
  it("loads synthetic MSP sandbox, drafts cited response, approves, and exports report", async () => {
    invokeMock.mockImplementation(async (cmd: string) => {
      if (cmd === "list_msp_clients") {
        return {
          ok: true,
          clients: [
            {
              client_id: "synthetic-msp-demo",
              display_name: "Synthetic MSP Demo",
              kb_doc_count: 3,
              learned_rule_count: 1,
              stats: {
                drafts_generated: 1,
                accepted_unchanged: 0,
                accepted_with_edits: 1,
                estimated_minutes_saved: 6.5,
              },
            },
          ],
        };
      }
      if (cmd === "seed_synthetic_ticket_sandbox") {
        return {
          ok: true,
          client_id: "synthetic-msp-demo",
          kb_docs: ["vpn_timeout_runbook.md"],
          synthetic_tickets: [
            {
              id: "SYN-1042",
              title: "VPN drops",
              category: "VPN / Remote Access",
              body: "VPN error 809 timeout",
            },
          ],
        };
      }
      if (cmd === "draft_ticket_response") {
        return {
          ok: true,
          draft_id: "draft-1",
          client_id: "synthetic-msp-demo",
          category: "VPN / Remote Access",
          client_reply: "Hi, please flush DNS and reconnect.",
          internal_notes: "Cited vpn_timeout_runbook.md.",
          citations: [
            {
              chunk_id: "vpn#1",
              source_file: "vpn_timeout_runbook.md",
              heading: "Troubleshooting Steps",
              line_start: 6,
              line_end: 12,
              snippet: "Flush DNS",
              score: 2.1,
            },
          ],
          flagged_instructions: [],
        };
      }
      if (cmd === "approve_ticket_draft") {
        return {
          ok: true,
          edited: false,
          learned_rule_saved: "Include follow-up window.",
        };
      }
      if (cmd === "export_msp_monthly_report") {
        return { ok: true, html: "<html>Monthly Proof Report</html>" };
      }
      return { ok: true };
    });

    render(<TicketWorkbenchPanel />);
    fireEvent.click(screen.getByText("Open workbench"));
    fireEvent.click(await screen.findByText("Load synthetic MSP sandbox"));

    await waitFor(() =>
      expect(screen.getByText(/Loaded synthetic MSP sandbox/)).toBeTruthy(),
    );

    fireEvent.click(screen.getByText("Analyze and draft"));
    expect(await screen.findByText(/vpn_timeout_runbook.md L6-12/)).toBeTruthy();

    fireEvent.click(screen.getByText("Approve and learn"));
    expect(await screen.findByText(/Include follow-up window/)).toBeTruthy();

    fireEvent.click(screen.getByText("Export monthly proof report (zero-PHI)"));
    expect(await screen.findByText(/Zero-PHI Monthly Proof Report ready/)).toBeTruthy();
  });
});
