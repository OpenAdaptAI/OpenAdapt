import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

const events = vi.hoisted(() => ({ handlers: new Map<string, (payload: unknown) => void>() }));

vi.mock("../lib/engine", async (importOriginal) => {
  const original = await importOriginal<typeof import("../lib/engine")>();
  return {
    ...original,
    engineTry: vi.fn(),
    engineInvoke: vi.fn(),
    onEngineEvent: vi.fn(async (name: string, handler: (payload: unknown) => void) => {
      events.handlers.set(name, handler);
      return () => events.handlers.delete(name);
    }),
  };
});

import { CMD, EVT, engineInvoke, engineTry } from "../lib/engine";
import { IntentProposals } from "./IntentProposals";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const proposal = {
  proposal_id: "p-1",
  workflow_id: "wf-1",
  workflow_name: "File an order",
  params: { due_date: "2026-12-28", copies: 2 },
  authority: "commit_final",
  source: "voice",
};

it("shows nothing until an agent proposes something", async () => {
  vi.mocked(engineTry).mockResolvedValueOnce({ ok: true, proposals: [] });
  const { container } = render(<IntentProposals onOpen={vi.fn()} />);
  await waitFor(() => expect(engineTry).toHaveBeenCalledTimes(1));
  expect(container.textContent).toBe("");

  vi.mocked(engineTry).mockResolvedValueOnce({ ok: true, proposals: [proposal] });
  await act(async () => events.handlers.get(EVT.INTENT_PROPOSALS_CHANGED)?.({}));
  expect(await screen.findByText("File an order")).toBeTruthy();
});

it("opens Run it with the values and starts nothing itself", async () => {
  vi.mocked(engineTry).mockResolvedValue({ ok: true, proposals: [proposal] });
  const onOpen = vi.fn();
  render(<IntentProposals onOpen={onOpen} />);

  expect(await screen.findByText("Your agent proposed these. Nothing has run.")).toBeTruthy();
  expect(screen.getByText(/2026-12-28/)).toBeTruthy();
  expect(screen.getByText(/Makes the final save, after you approve it\./)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Check values and run: File an order" }));
  expect(onOpen).toHaveBeenCalledWith("wf-1", { due_date: "2026-12-28", copies: "2" });
  expect(engineInvoke).not.toHaveBeenCalled();
});

it("dismisses a proposal", async () => {
  vi.mocked(engineTry).mockResolvedValue({ ok: true, proposals: [proposal] });
  vi.mocked(engineInvoke).mockResolvedValue({ ok: true, proposals: [] });
  render(<IntentProposals onOpen={vi.fn()} />);
  fireEvent.click(await screen.findByRole("button", { name: "Dismiss: File an order" }));
  await waitFor(() => expect(screen.queryByText("File an order")).toBeNull());
  expect(engineInvoke).toHaveBeenCalledWith(CMD.DISMISS_INTENT_PROPOSAL, { proposal_id: "p-1" });
});
