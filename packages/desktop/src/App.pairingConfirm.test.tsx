import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

// A connect link opened at launch is staged before the window listens, so the
// window asks the engine on mount. Nothing is redeemed until Allow, and Allow
// carries the request id the dialog showed.

vi.mock("./lib/engine", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./lib/engine")>();
  return {
    ...actual,
    engineTry: vi.fn(),
    engineInvoke: vi.fn(async () => ({})),
    onEngineEvent: vi.fn(() => Promise.resolve(() => {})),
    sidecarRunning: vi.fn(async () => true),
  };
});

vi.mock("./screens/Welcome", () => ({
  Welcome: () => <div>Welcome screen</div>,
}));

import App from "./App";
import { CMD, EVT, engineInvoke, engineTry, onEngineEvent } from "./lib/engine";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function engineWithPendingLink() {
  vi.mocked(engineTry).mockImplementation(async (command, _params, fallback) => {
    if (command === CMD.GET_AUTH_STATUS) return { authenticated: true };
    if (command === CMD.GET_WORKFLOWS) return [];
    if (command === CMD.GET_FIRST_WORKFLOW_STATE) return { ok: true, state: null };
    if (command === CMD.GET_NEEDS_ATTENTION) {
      return { count: 0, open_halts: 0, failed_runs: 0 };
    }
    if (command === CMD.GET_SYNC_STATE) return { state: "synced", queued: 0 };
    if (command === CMD.PAIRING_STATUS) {
      return {
        status: "pending_confirm",
        request_id: "req-42",
        host: "https://app.openadapt.ai",
        workspace: null,
        account: null,
        already_paired: true,
        current_host: "https://app.openadapt.ai",
      };
    }
    return fallback ?? null;
  });
}

function sent(command: string): boolean {
  return [
    ...vi.mocked(engineTry).mock.calls,
    ...vi.mocked(engineInvoke).mock.calls,
  ].some(([name]) => name === command);
}

it("asks before connecting and says it replaces the current pairing", async () => {
  engineWithPendingLink();
  render(<App />);
  const dialog = await screen.findByRole("alertdialog");
  expect(dialog.textContent).toContain("app.openadapt.ai");
  expect(dialog.textContent).toContain("Your connection stays as it is unless you then choose Switch.");
  expect(sent(CMD.PAIRING_ALLOW)).toBe(false);

  fireEvent.click(screen.getByRole("button", { name: "Allow" }));
  await waitFor(() =>
    expect(engineInvoke).toHaveBeenCalledWith(CMD.PAIRING_ALLOW, { request_id: "req-42" }),
  );
});

it("Not now redeems nothing", async () => {
  engineWithPendingLink();
  render(<App />);
  await screen.findByRole("alertdialog");
  fireEvent.click(screen.getByRole("button", { name: "Not now" }));
  await waitFor(() => expect(sent(CMD.PAIRING_DENY)).toBe(true));
  expect(sent(CMD.PAIRING_ALLOW)).toBe(false);
  expect(screen.queryByRole("alertdialog")).toBeNull();
});

it("shows a link that arrives while the app is open, and clears on declined", async () => {
  vi.mocked(engineTry).mockImplementation(async (command, _params, fallback) => {
    if (command === CMD.GET_AUTH_STATUS) return { authenticated: true };
    if (command === CMD.GET_WORKFLOWS) return [];
    if (command === CMD.GET_FIRST_WORKFLOW_STATE) return { ok: true, state: null };
    if (command === CMD.PAIRING_STATUS) return { status: "idle" };
    return fallback ?? null;
  });
  const handlers = new Map<string, (payload: unknown) => void>();
  vi.mocked(onEngineEvent).mockImplementation(((event: string, handler: (p: unknown) => void) => {
    handlers.set(event, handler);
    return Promise.resolve(() => {});
  }) as typeof onEngineEvent);

  render(<App />);
  await waitFor(() => expect(handlers.has(EVT.PAIRING_STATE)).toBe(true));
  expect(screen.queryByRole("alertdialog")).toBeNull();

  act(() =>
    handlers.get(EVT.PAIRING_STATE)?.({
      status: "pending_confirm",
      request_id: "req-7",
      host: "https://app.openadapt.ai",
      already_paired: false,
    }),
  );
  const dialog = await screen.findByRole("alertdialog");
  expect(dialog.textContent).toContain("app.openadapt.ai");
  expect(dialog.textContent).not.toContain("already connected");
  expect(sent(CMD.PAIRING_ALLOW)).toBe(false);

  act(() => handlers.get(EVT.PAIRING_STATE)?.({ status: "declined" }));
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
});

it("a second, different link replaces the question with an error, not a new Allow", async () => {
  vi.mocked(engineTry).mockImplementation(async (command, _params, fallback) => {
    if (command === CMD.GET_AUTH_STATUS) return { authenticated: true };
    if (command === CMD.GET_WORKFLOWS) return [];
    if (command === CMD.GET_FIRST_WORKFLOW_STATE) return { ok: true, state: null };
    if (command === CMD.PAIRING_STATUS) return { status: "idle" };
    return fallback ?? null;
  });
  const handlers = new Map<string, (payload: unknown) => void>();
  vi.mocked(onEngineEvent).mockImplementation(((event: string, handler: (p: unknown) => void) => {
    handlers.set(event, handler);
    return Promise.resolve(() => {});
  }) as typeof onEngineEvent);

  render(<App />);
  await waitFor(() => expect(handlers.has(EVT.PAIRING_STATE)).toBe(true));
  act(() =>
    handlers.get(EVT.PAIRING_STATE)?.({
      status: "pending_confirm",
      request_id: "req-7",
      host: "https://app.openadapt.ai",
      already_paired: true,
    }),
  );
  await screen.findByRole("alertdialog");

  // The engine drops both requests and reports it on pairing_state.
  act(() =>
    handlers.get(EVT.PAIRING_STATE)?.({
      status: "error",
      error:
        "Two different connect links arrived. Nothing changed. Open the link you created again.",
    }),
  );
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  expect(screen.getByRole("alert").textContent).toContain("Two different connect links arrived.");
  expect(screen.queryByRole("button", { name: "Allow" })).toBeNull();
  expect(sent(CMD.PAIRING_ALLOW)).toBe(false);
});

it("after Allow, only Switch makes the new workspace active; Keep discards it", async () => {
  vi.mocked(engineTry).mockImplementation(async (command, _params, fallback) => {
    if (command === CMD.GET_AUTH_STATUS) return { authenticated: true };
    if (command === CMD.GET_WORKFLOWS) return [];
    if (command === CMD.GET_FIRST_WORKFLOW_STATE) return { ok: true, state: null };
    if (command === CMD.PAIRING_STATUS) {
      return {
        status: "pending_switch",
        request_id: "sw-9",
        host: "https://app.openadapt.ai",
        workspace: { id: "6f9d2c1e-0b7a-4c3e-9a51-2d8f4b6e7a10", name: "Northside Clinic" },
        account: null,
        already_paired: true,
        current_workspace: null,
      };
    }
    return fallback ?? null;
  });
  render(<App />);
  const dialog = await screen.findByRole("alertdialog");
  expect(dialog.textContent).toContain("Northside Clinic");
  fireEvent.click(screen.getByRole("button", { name: "Keep current connection" }));
  await waitFor(() => expect(sent(CMD.PAIRING_KEEP)).toBe(true));
  expect(sent(CMD.PAIRING_SWITCH)).toBe(false);
  expect(screen.queryByRole("alertdialog")).toBeNull();
});
