import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

vi.mock("../lib/engine", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/engine")>();
  return {
    ...actual,
    engineTry: vi.fn(),
    engineInvoke: vi.fn(),
    openExternal: vi.fn(async () => {}),
    updaterAvailable: vi.fn(async () => false),
  };
});

import { CMD, engineInvoke, engineTry, openExternal } from "../lib/engine";
import type { PrivacySettings } from "../lib/types";
import { Settings } from "./Settings";

const ON: PrivacySettings = {
  usage_stats: null,
  usage_stats_enabled: true,
  show_usage_stats_notice: true,
  usage_stats_managed_by: null,
  usage_stats_managed_by_env: false,
  update_check: true,
  update_check_managed_by_env: false,
};

function show(privacy: PrivacySettings, lane = "cloud", events: unknown[] = []) {
  const answers: Record<string, unknown> = {
    [CMD.GET_PRIVACY_SETTINGS]: privacy,
    [CMD.GET_CONFIG]: { host: "https://app.openadapt.ai", deployment_lane: lane },
    [CMD.GET_RECENT_TELEMETRY_EVENTS]: { events },
  };
  vi.mocked(engineTry).mockImplementation((async (
    cmd: string,
    _params: unknown,
    fallback: unknown,
  ) => answers[cmd] ?? fallback) as typeof engineTry);
  render(
    <Settings auth={{ authenticated: false }} onConnectCloud={() => {}} onSignedOut={() => {}} />,
  );
}

const box = () =>
  screen.getByRole("checkbox", { name: /Share anonymous usage stats/ }) as HTMLInputElement;

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it("shows usage stats as on before any answer, and turns them off", async () => {
  show(ON);
  await waitFor(() => expect(box().checked).toBe(true));
  expect(box().disabled).toBe(false);

  const off = { ...ON, usage_stats: "off" as const, usage_stats_enabled: false };
  vi.mocked(engineInvoke).mockResolvedValue({ ok: true, ...off });
  fireEvent.click(box());
  await waitFor(() => expect(box().checked).toBe(false));
  expect(engineInvoke).toHaveBeenCalledWith(CMD.SET_USAGE_STATS, { share: false });
});

it.each([
  ["mdm_policy", false, /off by your organization's policy file \(policy\.toml\)/],
  ["env:DO_NOT_TRACK", false, /off by the environment variable DO_NOT_TRACK/],
  ["env:OPENADAPT_TELEMETRY", true, /on by the environment variable OPENADAPT_TELEMETRY/],
  ["workstation_mode", false, /OPENADAPT_WORKSTATION_MODE makes this computer a managed runner/],
  ["pyproject.toml", false, /off by the pyproject\.toml/],
  ["ci", false, /this is a CI machine/],
])("locks the switch and says why: %s", async (rule, enabled, hint) => {
  show({ ...ON, usage_stats: "share", usage_stats_enabled: enabled, usage_stats_managed_by: rule });
  expect(await screen.findByText(hint)).toBeTruthy();
  expect(box().disabled).toBe(true);
  expect(box().checked).toBe(enabled);
});

it("lists recent events when opened, and links to the details page", async () => {
  show(ON, "cloud", [{ event: "app_opened" }]);
  const drawer = screen
    .getByText("Inspect recent events (last 10)")
    .closest("details") as HTMLDetailsElement;
  drawer.open = true;
  fireEvent(drawer, new Event("toggle"));
  expect((await screen.findByLabelText("Recent usage events")).textContent).toContain("app_opened");

  fireEvent.click(screen.getByRole("button", { name: "What usage stats include" }));
  expect(openExternal).toHaveBeenCalledWith("https://openadapt.ai/telemetry");
});

it("explains zero egress only when data stays in the customer's environment", async () => {
  show(ON, "byoc");
  expect(await screen.findByText(/For strict zero egress, set\s+OPENADAPT_TELEMETRY=0/)).toBeTruthy();
  cleanup();
  show(ON);
  await waitFor(() => expect(box().checked).toBe(true));
  expect(screen.queryByText(/For strict zero egress/)).toBeNull();
});
