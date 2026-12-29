import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

const events = vi.hoisted(() => ({ handlers: new Map<string, (payload: unknown) => void>() }));

vi.mock("../lib/engine", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/engine")>();
  return {
    ...actual,
    engineTry: vi.fn(),
    engineInvoke: vi.fn(),
    openExternal: vi.fn(async () => {}),
    onEngineEvent: vi.fn((event: string, handler: (payload: unknown) => void) => {
      events.handlers.set(event, handler);
      return Promise.resolve(() => events.handlers.delete(event));
    }),
  };
});

import { CMD, EVT, engineInvoke, engineTry, openExternal } from "../lib/engine";
import type { PrivacySettings, UpdateStatus } from "../lib/types";
import { UpdateNotice, UsageStatsPrompt } from "./PrivacyNotices";

const UNANSWERED: PrivacySettings = {
  usage_stats: null,
  usage_stats_enabled: true,
  show_usage_stats_notice: true,
  usage_stats_managed_by: null,
  usage_stats_managed_by_env: false,
  update_check: true,
  update_check_managed_by_env: false,
};

const RELEASE_URL =
  "https://github.com/OpenAdaptAI/OpenAdapt/releases/tag/openadapt-desktop-v0.26.0";

function update(overrides: Partial<UpdateStatus> = {}): UpdateStatus {
  return {
    enabled: true,
    managed_by_env: false,
    current_version: "0.25.0",
    latest_version: "0.26.0",
    available: true,
    url: RELEASE_URL,
    checked_at: 1,
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  events.handlers.clear();
});

const TITLE = "Anonymous usage stats are on";

it("says usage stats are on, and Got it keeps them on", async () => {
  vi.mocked(engineTry).mockResolvedValue(UNANSWERED);
  vi.mocked(engineInvoke).mockResolvedValue({ ok: true });
  render(<UsageStatsPrompt engineUp />);

  expect(await screen.findByText(TITLE)).toBeTruthy();
  expect(
    screen.getByText(
      "OpenAdapt sends anonymous counts of which features are used and whether they work (app version, OS, random install ID). Never recordings, screenshots, keystrokes, window titles, file paths, or task text.",
    ),
  ).toBeTruthy();
  expect(engineInvoke).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Got it" }));
  await waitFor(() =>
    expect(engineInvoke).toHaveBeenCalledWith(CMD.SET_USAGE_STATS, { share: true }),
  );
  await waitFor(() => expect(screen.queryByText(TITLE)).toBeNull());
});

it("turns usage stats off from the notice", async () => {
  vi.mocked(engineTry).mockResolvedValue(UNANSWERED);
  vi.mocked(engineInvoke).mockResolvedValue({ ok: true });
  render(<UsageStatsPrompt engineUp />);

  fireEvent.click(await screen.findByRole("button", { name: "Turn off" }));
  await waitFor(() =>
    expect(engineInvoke).toHaveBeenCalledWith(CMD.SET_USAGE_STATS, { share: false }),
  );
  await waitFor(() => expect(screen.queryByText(TITLE)).toBeNull());
});

it("keeps the notice up when the choice isn't saved", async () => {
  vi.mocked(engineTry).mockResolvedValue(UNANSWERED);
  vi.mocked(engineInvoke).mockRejectedValue(new Error("engine down"));
  render(<UsageStatsPrompt engineUp />);

  fireEvent.click(await screen.findByRole("button", { name: "Turn off" }));
  expect(await screen.findByText(/Your choice wasn't saved/)).toBeTruthy();
  expect(screen.getByText(TITLE)).toBeTruthy();
});

it("shows what was sent, read only when opened", async () => {
  const sent = { event: "app_opened", api_key: "[redacted]", properties: { os: "macos" } };
  vi.mocked(engineTry).mockImplementation((async (cmd: string) =>
    cmd === CMD.GET_RECENT_TELEMETRY_EVENTS ? { events: [sent] } : UNANSWERED) as typeof engineTry);
  render(<UsageStatsPrompt engineUp />);

  const summary = await screen.findByText("Inspect what's sent");
  expect(engineTry).not.toHaveBeenCalledWith(CMD.GET_RECENT_TELEMETRY_EVENTS, {}, null);

  const drawer = summary.closest("details") as HTMLDetailsElement;
  drawer.open = true;
  fireEvent(drawer, new Event("toggle"));
  const shown = await screen.findByLabelText("Recent usage events");
  expect(JSON.parse(shown.textContent ?? "")).toEqual([sent]);
});

it("stays quiet once answered, when a rule decides, or with no engine", async () => {
  vi.mocked(engineTry).mockResolvedValue({ ...UNANSWERED, show_usage_stats_notice: false });
  render(<UsageStatsPrompt engineUp />);
  await waitFor(() => expect(engineTry).toHaveBeenCalled());
  expect(screen.queryByText(TITLE)).toBeNull();
  cleanup();

  vi.mocked(engineTry).mockResolvedValue(null);
  render(<UsageStatsPrompt engineUp={false} />);
  await waitFor(() => expect(engineTry).toHaveBeenCalledTimes(2));
  expect(screen.queryByText(TITLE)).toBeNull();
});

it("shows an available update with a download link, and can be dismissed", async () => {
  vi.mocked(engineTry).mockResolvedValue(update());
  render(<UpdateNotice engineUp />);

  expect(await screen.findByText(/OpenAdapt 0.26.0 is available/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Download" }));
  expect(openExternal).toHaveBeenCalledWith(RELEASE_URL);

  fireEvent.click(screen.getByRole("button", { name: "Dismiss update notice" }));
  expect(screen.queryByText(/is available/)).toBeNull();
});

it("stays quiet when up to date or turned off, and follows the check event", async () => {
  vi.mocked(engineTry).mockResolvedValue(update({ available: false, latest_version: "0.25.0" }));
  render(<UpdateNotice engineUp />);
  await waitFor(() => expect(engineTry).toHaveBeenCalledWith(CMD.GET_UPDATE_STATUS, {}, null));
  expect(screen.queryByText(/is available/)).toBeNull();

  act(() => events.handlers.get(EVT.UPDATE_STATUS)?.(update({ enabled: false })));
  expect(screen.queryByText(/is available/)).toBeNull();

  act(() => events.handlers.get(EVT.UPDATE_STATUS)?.(update()));
  expect(await screen.findByText(/OpenAdapt 0.26.0 is available/)).toBeTruthy();
});

it("keeps a newer available-release event when an older initial GET resolves later", async () => {
  let resolveInitial!: (status: UpdateStatus) => void;
  vi.mocked(engineTry).mockReturnValue(
    new Promise<UpdateStatus>((resolve) => {
      resolveInitial = resolve;
    }) as ReturnType<typeof engineTry>,
  );
  render(<UpdateNotice engineUp />);

  const handler = events.handlers.get(EVT.UPDATE_STATUS);
  expect(handler).toBeDefined();
  act(() => handler?.(update({ latest_version: "0.26.0", available: true, checked_at: 200 })));
  expect(await screen.findByText(/OpenAdapt 0.26.0 is available/)).toBeTruthy();

  await act(async () => {
    resolveInitial(update({ latest_version: null, available: false, checked_at: 100 }));
  });

  // A stale initial GET must not hide the newer event-driven notice.
  expect(screen.getByText(/OpenAdapt 0.26.0 is available/)).toBeTruthy();
});

it("keeps the release-notes email off by default and sends nothing until Subscribe", async () => {
  vi.mocked(engineTry).mockResolvedValue(UNANSWERED);
  vi.mocked(engineInvoke).mockResolvedValue({ ok: true });
  render(<UsageStatsPrompt engineUp />);

  const box = (await screen.findByLabelText("Get release notes by email")) as HTMLInputElement;
  expect(box.checked).toBe(false);
  expect(screen.queryByLabelText("Email for release notes")).toBeNull();

  fireEvent.click(box);
  const input = screen.getByLabelText("Email for release notes");
  expect(engineInvoke).not.toHaveBeenCalled();
  const subscribe = screen.getByRole("button", { name: "Subscribe" }) as HTMLButtonElement;
  expect(subscribe.disabled).toBe(true);

  fireEvent.change(input, { target: { value: " ops@example.com " } });
  fireEvent.click(subscribe);
  await waitFor(() =>
    expect(engineInvoke).toHaveBeenCalledWith(CMD.SUBSCRIBE_RELEASE_NOTES, { email: "ops@example.com" }),
  );
  expect(await screen.findByText(/Release notes will come by email/)).toBeTruthy();
  // The usage-stats answer is untouched by the signup.
  expect(engineInvoke).toHaveBeenCalledTimes(1);
});

it("shows the engine's error when the signup fails", async () => {
  vi.mocked(engineTry).mockResolvedValue(UNANSWERED);
  vi.mocked(engineInvoke).mockResolvedValue({ ok: false, error: "Enter an email address, like you@company.com." });
  render(<UsageStatsPrompt engineUp />);
  fireEvent.click(await screen.findByLabelText("Get release notes by email"));
  fireEvent.change(screen.getByLabelText("Email for release notes"), { target: { value: "nope" } });
  fireEvent.click(screen.getByRole("button", { name: "Subscribe" }));
  expect(await screen.findByText(/like you@company.com/)).toBeTruthy();
});
