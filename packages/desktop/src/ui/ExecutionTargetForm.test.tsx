import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CMD, engineTry } from "../lib/engine";
import type { CapabilityReport, ExecutionTarget } from "../lib/types";
import { ExecutionTargetForm, capabilityPill, switchRdpTransport } from "./ExecutionTargetForm";

vi.mock("../lib/engine", async (importOriginal) => {
  const original = await importOriginal<typeof import("../lib/engine")>();
  return {
    ...original,
    engineTry: vi.fn(),
  };
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const WINDOWS = [
  { preset: "windows_app", window_id: 4242, owner: "WindowsApp", title: "Client A" },
  { preset: "mstsc", window_id: 77, owner: "mstsc.exe", title: "" },
];

/** Answer by command, with every runtime feature available or none. */
function engineAnswers(available: boolean) {
  const answer = { available, reason: available ? "Works here." : "Not in this version." };
  vi.mocked(engineTry).mockImplementation(async (command) => {
    if (command === CMD.GET_CAPABILITIES) return report();
    if (command === CMD.GET_RUNTIME_CAPABILITIES) {
      return {
        capabilities: {
          human_yield: answer,
          pause_on_call: answer,
          remote_window_presets: answer,
        },
      };
    }
    if (command === CMD.LIST_HOST_WINDOWS) return { ok: true, windows: WINDOWS };
    return null;
  });
}

beforeEach(() => engineAnswers(true));

const YIELD = "Pause immediately when I move the mouse or type (human takeover)";
const CALL = "Auto-pause while a microphone or call (Teams, Zoom, Meet) is active";

/** The form as a screen uses it: each change becomes the next target. */
function Live({ start, seen }: { start: ExecutionTarget; seen: ExecutionTarget[] }) {
  const [target, setTarget] = useState(start);
  return (
    <ExecutionTargetForm
      target={target}
      onChange={(next) => {
        seen.push(next);
        setTarget(next);
      }}
      idPrefix="t"
      capabilities={report()}
    />
  );
}

function report(): CapabilityReport {
  return {
    schema: "openadapt-desktop.capability-report/v1",
    generated_at: "2026-07-26T00:00:00+00:00",
    host: { os: "Darwin", os_version: "15.5", arch: "arm64", app_version: "0.14.0" },
    surfaces: {
      web: {
        state: "available",
        detail: "Playwright with a local Chromium build is ready.",
        remediation: null,
        driver: { name: "playwright", version: "1.50.0" },
      },
      macos: {
        state: "permission_required",
        detail: "macOS has not granted this app the Accessibility permission.",
        remediation:
          "Open System Settings > Privacy & Security > Accessibility, enable OpenAdapt Desktop.",
        driver: { name: "pyobjc-framework-applicationservices", version: "10.3" },
      },
      citrix: {
        state: "driver_required",
        detail: "No Citrix Workspace client app was found on this host.",
        remediation: "Install the Citrix Workspace app from citrix.com.",
        driver: { name: "Citrix Workspace", version: null },
      },
      linux: {
        state: "unsupported_host",
        detail: "The Linux AT-SPI surface cannot exist on Darwin.",
        remediation: "Run OpenAdapt Desktop on the Linux host.",
        driver: null,
      },
    },
  };
}

function renderForm(
  target: ExecutionTarget,
  capabilities: CapabilityReport | null | undefined,
  onChange: (t: ExecutionTarget) => void = () => {},
) {
  return render(
    <ExecutionTargetForm
      target={target}
      onChange={onChange}
      idPrefix="t"
      capabilities={capabilities}
    />,
  );
}

it("shows Available only for a detected-available surface", () => {
  renderForm({ backend: "web" }, report());
  expect(screen.getByText("Available")).toBeTruthy();
});

it("shows Permission required with the remediation text", () => {
  renderForm({ backend: "macos" }, report());
  expect(screen.getByText("Permission required")).toBeTruthy();
  expect(
    screen.getByText(/Privacy & Security > Accessibility/),
  ).toBeTruthy();
});

it("shows Driver required with the exact install remediation", () => {
  renderForm({ backend: "citrix" }, report());
  expect(screen.getByText("Driver required")).toBeTruthy();
  expect(
    screen.getByText(/Install the Citrix Workspace app from citrix\.com\./),
  ).toBeTruthy();
});

it("shows Not on this host for an unsupported surface", () => {
  renderForm({ backend: "linux" }, report());
  expect(screen.getByText("Not on this host")).toBeTruthy();
  expect(screen.getByText(/cannot exist on Darwin/)).toBeTruthy();
});

it("never claims Available before detection arrives", () => {
  renderForm({ backend: "web" }, null);
  expect(screen.queryByText("Available")).toBeNull();
  expect(screen.getByText("Checking availability")).toBeTruthy();
});

it("keeps every surface selectable even when not available", () => {
  const changes: ExecutionTarget[] = [];
  renderForm({ backend: "web" }, report(), (t) => changes.push(t));
  const select = screen.getByLabelText("App type") as HTMLSelectElement;
  expect(select.options.length).toBe(6);
  fireEvent.change(select, { target: { value: "citrix" } });
  expect(changes).toEqual([{ backend: "citrix" }]);
});

it("fetches the capability report from the engine when no prop is given", async () => {
  render(
    <ExecutionTargetForm
      target={{ backend: "macos" }}
      onChange={() => {}}
      idPrefix="t"
    />,
  );
  await waitFor(() =>
    expect(screen.getByText("Permission required")).toBeTruthy(),
  );
  expect(vi.mocked(engineTry)).toHaveBeenCalledWith(
    "get_capabilities",
    {},
    null,
  );
});

it("maps every capability state to a pill and unknown input to neutral", () => {
  expect(capabilityPill(null).label).toBe("Checking availability");
  expect(capabilityPill(report().surfaces.web).label).toBe("Available");
  expect(capabilityPill(report().surfaces.macos).label).toBe("Permission required");
  expect(capabilityPill(report().surfaces.citrix).label).toBe("Driver required");
  expect(capabilityPill(report().surfaces.linux).label).toBe("Not on this host");
});

it("lets a browser task name the signed-in browser its runs start from", () => {
  const onChange = vi.fn();
  renderForm({ backend: "web", url: "http://127.0.0.1:9401/front/" }, report(), onChange);

  const field = screen.getByLabelText("Signed-in browser (optional)");
  fireEvent.change(field, { target: { value: "http://127.0.0.1:9334" } });

  expect(onChange).toHaveBeenCalledWith({
    backend: "web",
    url: "http://127.0.0.1:9401/front/",
    browser_cdp_endpoint: "http://127.0.0.1:9334",
  });
});

it("names the picked window's owner and title in one change", async () => {
  const seen: ExecutionTarget[] = [];
  render(<Live start={{ backend: "rdp", rdp_window: "" }} seen={seen} />);
  const detect = screen.getByRole("button", { name: "Detect open VDI windows" });
  await waitFor(() => expect((detect as HTMLButtonElement).disabled).toBe(false));
  fireEvent.click(detect);
  const picker = await screen.findByLabelText("Select detected VDI window");

  fireEvent.change(picker, { target: { value: "4242" } });
  expect(seen).toEqual([
    { backend: "rdp", rdp_window: "WindowsApp", rdp_window_title: "Client A" },
  ]);
  expect((picker as HTMLSelectElement).value).toBe("4242");

  // A window without a title doesn't keep the last window's title.
  fireEvent.change(picker, { target: { value: "77" } });
  expect(seen[1].rdp_window).toBe("mstsc.exe");
  expect(seen[1].rdp_window_title).toBeUndefined();
});

it("sets the preset, session name and both pauses where they work", async () => {
  const seen: ExecutionTarget[] = [];
  render(<Live start={{ backend: "rdp", rdp_window: "" }} seen={seen} />);
  const takeover = screen.getByLabelText(YIELD) as HTMLInputElement;
  await waitFor(() => expect(takeover.disabled).toBe(false));

  fireEvent.change(screen.getByLabelText("Remote desktop preset"), {
    target: { value: "windows_app" },
  });
  fireEvent.change(screen.getByLabelText("Session name (optional)"), {
    target: { value: "client-a" },
  });
  fireEvent.click(takeover);
  fireEvent.click(screen.getByLabelText(CALL));
  expect(seen[seen.length - 1]).toMatchObject({
    rdp_preset: "windows_app",
    session_id: "client-a",
    human_yield: true,
    pause_on_call: true,
  });

  // Turning one off is sent as "off", not left out.
  fireEvent.click(takeover);
  expect(seen[seen.length - 1].human_yield).toBe(false);
});

it("can't turn on what doesn't work here, and says why", async () => {
  engineAnswers(false);
  renderForm({ backend: "rdp", rdp_window: "" }, report());
  expect((await screen.findAllByText("Not in this version.")).length).toBe(3);
  for (const label of [YIELD, CALL, "Remote desktop preset"]) {
    expect((screen.getByLabelText(label) as HTMLInputElement).disabled).toBe(true);
  }
  const detect = screen.getByRole("button", { name: "Detect open VDI windows" });
  expect((detect as HTMLButtonElement).disabled).toBe(true);
});

it("lets a saved setting that can't work here be turned off", async () => {
  engineAnswers(false);
  const seen: ExecutionTarget[] = [];
  render(
    <Live start={{ backend: "citrix", rdp_window: "Citrix", human_yield: true }} seen={seen} />,
  );
  expect(await screen.findByText(/won't start a run until you turn it off/)).toBeTruthy();
  const takeover = screen.getByLabelText(YIELD) as HTMLInputElement;
  expect(takeover.disabled).toBe(false);
  fireEvent.click(takeover);
  expect(seen[0].human_yield).toBe(false);
  expect(takeover.disabled).toBe(true);
});

it("keeps an explicit off when the connection type changes", () => {
  const off = { backend: "rdp" as const, human_yield: false, pause_on_call: false };
  expect(switchRdpTransport(off, "window")).toMatchObject({
    human_yield: false,
    pause_on_call: false,
  });
  expect("human_yield" in switchRdpTransport({ backend: "rdp" }, "window")).toBe(false);
});
