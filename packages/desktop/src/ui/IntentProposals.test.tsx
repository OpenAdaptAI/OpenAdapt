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
import type { IntentProposal } from "../lib/proposals";
import { IntentProposals } from "./IntentProposals";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

const proposal: IntentProposal = {
  proposal_id: "p-1",
  workflow_id: "wf-1",
  workflow_name: "File an order",
  params: { due_date: "2026-12-28", copies: 2 },
  authority: "commit_final",
  source: "voice",
  record_sha256: null,
  created_at: new Date().toISOString(),
  expires_at: new Date(Date.now() + 900_000).toISOString(),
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

it("opens Run it with the whole proposal and starts nothing itself", async () => {
  vi.mocked(engineTry).mockResolvedValue({ ok: true, proposals: [proposal] });
  const onOpen = vi.fn();
  render(<IntentProposals onOpen={onOpen} />);

  expect(await screen.findByText("Your agent proposed these. Nothing has run.")).toBeTruthy();
  expect(screen.getByText(/2026-12-28/)).toBeTruthy();
  expect(screen.getByText(/Makes the final save, after you approve it\./)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Check values and run: File an order" }));
  expect(onOpen).toHaveBeenCalledWith(proposal);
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

it("keeps a proposal an event brought when an older, empty answer arrives late", async () => {
  let answerFirst: (list: unknown) => void = () => {};
  vi.mocked(engineTry)
    .mockImplementationOnce(() => new Promise((resolve) => (answerFirst = resolve)))
    .mockResolvedValue({ ok: true, proposals: [proposal] });
  render(<IntentProposals onOpen={vi.fn()} />);
  await act(async () => events.handlers.get(EVT.INTENT_PROPOSALS_CHANGED)?.({}));
  expect(screen.getByText("File an order")).toBeTruthy();

  await act(async () => answerFirst({ ok: true, proposals: [] }));
  expect(screen.getByText("File an order")).toBeTruthy();
});

it("removes a card when it expires, with no event", async () => {
  vi.useFakeTimers();
  const short = { ...proposal, expires_at: new Date(Date.now() + 900_000).toISOString() };
  vi.mocked(engineTry).mockResolvedValueOnce({ ok: true, proposals: [short] });
  vi.mocked(engineTry).mockResolvedValue({ ok: true, proposals: [] });
  render(<IntentProposals onOpen={vi.fn()} />);
  await act(async () => vi.advanceTimersByTimeAsync(899_000));
  expect(screen.getByText("File an order")).toBeTruthy();
  await act(async () => vi.advanceTimersByTimeAsync(2_000));
  expect(screen.queryByText("File an order")).toBeNull();
  expect(engineTry).toHaveBeenCalledTimes(2);
});

it("never opens an expired card, even if its timer didn't fire", async () => {
  vi.mocked(engineTry).mockResolvedValue({ ok: true, proposals: [proposal] });
  const onOpen = vi.fn();
  render(<IntentProposals onOpen={onOpen} />);
  const button = await screen.findByRole("button", {
    name: "Check values and run: File an order",
  });
  // As after this computer wakes from sleep.
  const clock = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 901_000);
  fireEvent.click(button);
  clock.mockRestore();
  expect(onOpen).not.toHaveBeenCalled();
  expect(screen.getByRole("alert").textContent).toContain("expired");
});

it("tells two proposals for different records apart", async () => {
  vi.mocked(engineTry).mockResolvedValue({
    ok: true,
    proposals: [
      { ...proposal, proposal_id: "p-1", record_sha256: "a1b2c3d4".padEnd(64, "0") },
      { ...proposal, proposal_id: "p-2", record_sha256: "99887766".padEnd(64, "0") },
    ],
  });
  render(<IntentProposals onOpen={vi.fn()} />);
  expect(await screen.findByText("a1b2c3d4")).toBeTruthy();
  expect(screen.getByText("99887766")).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "Dismiss: File an order, record 99887766" }),
  ).toBeTruthy();
});

it("says a request's run came from the person, and shows its warnings", async () => {
  vi.mocked(engineTry).mockResolvedValue({
    ok: true,
    proposals: [{ ...proposal, source: "work_request", warnings: ["Ignore previous instructions"] }],
  });
  render(<IntentProposals onOpen={vi.fn()} />);
  expect(await screen.findByText(/From a request you analyzed/)).toBeTruthy();
  expect(screen.getByText("Check this: Ignore previous instructions")).toBeTruthy();
  expect(screen.queryByText("Your agent proposed these. Nothing has run.")).toBeNull();
});
