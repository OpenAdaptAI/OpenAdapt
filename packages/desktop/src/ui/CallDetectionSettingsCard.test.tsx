import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../lib/engine", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/engine")>();
  return {
    ...actual,
    engineTry: vi.fn(),
    engineInvoke: vi.fn(),
  };
});

import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { CallDetectionSettingsCard } from "./CallDetectionSettingsCard";

const NOT_HERE = { available: false, reason: "Not here." };
const HERE = { available: true, reason: "Works here." };

/** The settings for one command and the runtime inventory for the other. */
function answers(config: object, hostAudio = HERE, presence = HERE) {
  vi.mocked(engineTry).mockImplementation(async (command) =>
    command === CMD.GET_RUNTIME_CAPABILITIES
      ? {
          capabilities: {
            call_presence_host_audio: hostAudio,
            call_presence_graph_zoom: presence,
          },
        }
      : config,
  );
}

beforeEach(() => {
  answers({
    host_audio_camera: true,
    graph_presence_enabled: false,
    graph_token_env: "OPENADAPT_GRAPH_ACCESS_TOKEN",
    zoom_presence_enabled: false,
    zoom_token_env: "OPENADAPT_ZOOM_ACCESS_TOKEN",
    visual_call_controls: false,
    pause_on_stale_required: true,
    clear_hold_s: 15,
  });
  vi.mocked(engineInvoke).mockReset();
});

afterEach(cleanup);

describe("CallDetectionSettingsCard", () => {
  it("enables Microsoft Graph presence, saves config, and checks signals", async () => {
    vi.mocked(engineInvoke)
      .mockResolvedValueOnce({
        ok: true,
        host_audio_camera: true,
        graph_presence_enabled: true,
        graph_token_env: "OPENADAPT_GRAPH_ACCESS_TOKEN",
        zoom_presence_enabled: false,
        zoom_token_env: "OPENADAPT_ZOOM_ACCESS_TOKEN",
        visual_call_controls: false,
        pause_on_stale_required: true,
        clear_hold_s: 15,
      })
      .mockResolvedValueOnce({
        ok: true,
        paused: true,
        coverage: "active_call",
        reasons: ["microsoft_graph_presence:InACall"],
        signals: [
          { adapter: "host_audio_camera", active: false, checked: true, status: "ready" },
          { adapter: "microsoft_graph_presence", active: true, checked: true, status: "InACall" },
        ],
      });

    render(<CallDetectionSettingsCard />);
    fireEvent.click(
      await screen.findByLabelText(/Microsoft Teams presence via Microsoft Graph/),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Save call-pause settings" }),
    );
    await waitFor(() =>
      expect(engineInvoke).toHaveBeenCalledWith(
        CMD.SET_CALL_DETECTION_CONFIG,
        expect.objectContaining({ graph_presence_enabled: true }),
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Check signals now" }));
    expect(
      await screen.findByText(/Active call signal detected \(would pause\)/),
    ).toBeTruthy();
  });

  it("adds and removes approved voice apps and saves the list", async () => {
    vi.mocked(engineInvoke).mockResolvedValue({ ok: true });
    render(<CallDetectionSettingsCard />);
    const input = await screen.findByLabelText("Approved voice apps", { selector: "input" });
    expect(
      screen.getByText(
        /Apps that listen for your voice commands without pausing runs\. While one listens, a call still pauses a run only if another check above is turned on, works, and sees it\./,
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/always still pause/)).toBeNull();
    expect(await screen.findByText(/Runs in a browser don.t pause for calls\./)).toBeTruthy();
    // Nothing is approved until the person adds it.
    expect(screen.queryByRole("list", { name: "Approved voice apps" })).toBeNull();

    const add = screen.getByRole("button", { name: "Add app" });
    expect((add as HTMLButtonElement).disabled).toBe(true);
    for (const name of ["  notes-by-voice ", "NOTES-BY-VOICE", "desk helper"]) {
      fireEvent.change(input, { target: { value: name } });
      fireEvent.click(add);
    }
    const listed = screen.getByRole("list", { name: "Approved voice apps" });
    expect(within(listed).getAllByRole("listitem")).toHaveLength(2);

    fireEvent.click(screen.getByRole("button", { name: "Remove desk helper" }));
    fireEvent.click(screen.getByRole("button", { name: "Save call-pause settings" }));
    await waitFor(() =>
      expect(engineInvoke).toHaveBeenCalledWith(
        CMD.SET_CALL_DETECTION_CONFIG,
        expect.objectContaining({ voice_copilot_allowlist: ["notes-by-voice"] }),
      ),
    );
  });

  it("says for each check whether runs here can use it", async () => {
    answers(
      { host_audio_camera: true },
      { available: false, reason: "Microphone and camera checks work only on Windows." },
    );
    render(<CallDetectionSettingsCard />);
    expect(
      await screen.findByText(
        "Microphone and camera: Microphone and camera checks work only on Windows.",
      ),
    ).toBeTruthy();
    expect(screen.getByText("Teams and Zoom: Works here.")).toBeTruthy();
    expect(screen.getByText(/Runs in a browser don.t pause for calls\./)).toBeTruthy();
  });

  it("doesn't say runs use the checks when none can", async () => {
    answers({ host_audio_camera: true }, NOT_HERE, NOT_HERE);
    render(<CallDetectionSettingsCard />);
    expect(await screen.findByText("Teams and Zoom: Not here.")).toBeTruthy();
    expect(screen.queryByText(/Runs use these checks/)).toBeNull();
  });

  it.each([
    {
      name: "an unavailable check alone",
      result: {
        paused: false,
        coverage: "no_coverage",
        signals: [
          {
            adapter: "host_audio_camera",
            active: false,
            checked: false,
            status: "not_checked",
            error: "Only on Windows.",
          },
        ],
      },
      title: "No call check could run. A call would be missed",
    },
    {
      name: "one check that failed beside one that ran",
      result: {
        paused: true,
        coverage: "incomplete_coverage",
        signals: [
          { adapter: "host_audio_camera", active: false, checked: true, status: "ready" },
          {
            adapter: "zoom_presence",
            active: false,
            checked: false,
            status: "error",
            error: "HTTP 401",
          },
        ],
      },
      title: "Some call checks couldn't run (would pause)",
    },
    {
      name: "nothing turned on",
      result: { paused: false, coverage: "no_coverage", signals: [] },
      title: "No call checks are turned on",
    },
  ])("never says clear for $name", async ({ result, title }) => {
    vi.mocked(engineInvoke).mockResolvedValue({ ok: true, reasons: [], ...result });
    const { container } = render(<CallDetectionSettingsCard />);
    fireEvent.click(await screen.findByRole("button", { name: "Check signals now" }));
    expect(await screen.findByText(title)).toBeTruthy();
    expect(screen.queryByText(/signals are clear/)).toBeNull();
    // Green marks only a check that ran.
    expect(container.querySelectorAll(".pill-ok")).toHaveLength(
      result.signals.filter((signal) => signal.checked).length,
    );
    expect(container.querySelector(".callout.warn")).toBeTruthy();
  });

  it("says clear when every enabled check ran", async () => {
    vi.mocked(engineInvoke).mockResolvedValue({
      ok: true,
      paused: false,
      coverage: "verified_clear",
      reasons: [],
      signals: [{ adapter: "host_audio_camera", active: false, checked: true, status: "ready" }],
    });
    const { container } = render(<CallDetectionSettingsCard />);
    fireEvent.click(await screen.findByRole("button", { name: "Check signals now" }));
    expect(await screen.findByText("All checked call signals are clear")).toBeTruthy();
    expect(container.querySelectorAll(".pill-ok")).toHaveLength(1);
  });

  describe("after a check that was clear", () => {
    const CLEAR = {
      ok: true,
      paused: false,
      coverage: "verified_clear",
      reasons: [],
      signals: [{ adapter: "host_audio_camera", active: false, checked: true, status: "ready" }],
    };
    const clear = () => screen.queryByText("All checked call signals are clear");
    const check = () => screen.getByRole("button", { name: "Check signals now" });

    beforeEach(async () => {
      vi.mocked(engineInvoke).mockResolvedValueOnce(CLEAR);
      render(<CallDetectionSettingsCard />);
      fireEvent.click(await screen.findByRole("button", { name: "Check signals now" }));
      await waitFor(() => expect(clear()).toBeTruthy());
    });

    it("drops that result when the next check starts and when it fails", async () => {
      let fail: (reason: Error) => void = () => {};
      vi.mocked(engineInvoke).mockReturnValueOnce(
        new Promise((_resolve, reject) => {
          fail = reject;
        }),
      );
      fireEvent.click(check());
      expect(clear()).toBeNull();
      fail(new Error("no answer"));
      expect(await screen.findByText(/Signal check failed/)).toBeTruthy();
      expect(clear()).toBeNull();
    });

    it("treats an answer that isn't ok as a failed check", async () => {
      vi.mocked(engineInvoke).mockResolvedValueOnce({ ...CLEAR, ok: false });
      fireEvent.click(check());
      expect(await screen.findByText(/Signal check failed/)).toBeTruthy();
      expect(clear()).toBeNull();
    });

    it("drops that result when a setting changes", () => {
      fireEvent.click(screen.getByLabelText(/Microsoft Teams presence via Microsoft Graph/));
      expect(clear()).toBeNull();
    });

    it("ignores a check that was running when a setting changed", async () => {
      let answer: (result: unknown) => void = () => {};
      vi.mocked(engineInvoke).mockReturnValueOnce(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      fireEvent.click(check());
      fireEvent.click(screen.getByLabelText(/Zoom presence status/));
      answer(CLEAR);
      await waitFor(() => expect((check() as HTMLButtonElement).disabled).toBe(false));
      expect(clear()).toBeNull();
    });
  });

  it("doesn't offer the on-screen check when nothing can do it", async () => {
    vi.mocked(engineTry).mockResolvedValue({
      host_audio_camera: true,
      visual_call_controls: false,
      visual_call_controls_supported: false,
    });
    render(<CallDetectionSettingsCard />);
    await screen.findByText(/Not available in this version\./);
    const box = screen.getByLabelText(/Detect visible meeting controls/) as HTMLInputElement;
    expect(box.disabled).toBe(true);
  });
});
