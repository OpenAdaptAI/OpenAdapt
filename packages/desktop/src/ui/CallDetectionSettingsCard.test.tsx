import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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

beforeEach(() => {
  vi.mocked(engineTry).mockResolvedValue({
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
        reasons: ["microsoft_graph_presence:InACall"],
        signals: [
          { adapter: "host_audio_camera", active: false, status: "ready" },
          { adapter: "microsoft_graph_presence", active: true, status: "InACall" },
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
        /Apps that listen for your voice commands without pausing runs\. Active calls always still pause\./,
      ),
    ).toBeTruthy();
    // Nothing is approved until the person adds it.
    expect(screen.queryByRole("list", { name: "Approved voice apps" })).toBeNull();

    const add = screen.getByRole("button", { name: "Add app" });
    expect((add as HTMLButtonElement).disabled).toBe(true);
    for (const name of ["  notes-by-voice ", "NOTES-BY-VOICE", "desk helper"]) {
      fireEvent.change(input, { target: { value: name } });
      fireEvent.click(add);
    }
    expect(screen.getAllByRole("listitem")).toHaveLength(2);

    fireEvent.click(screen.getByRole("button", { name: "Remove desk helper" }));
    fireEvent.click(screen.getByRole("button", { name: "Save call-pause settings" }));
    await waitFor(() =>
      expect(engineInvoke).toHaveBeenCalledWith(
        CMD.SET_CALL_DETECTION_CONFIG,
        expect.objectContaining({ voice_copilot_allowlist: ["notes-by-voice"] }),
      ),
    );
  });

  it("says when this version's runs can't use the voice app list", async () => {
    vi.mocked(engineTry).mockResolvedValue({
      host_audio_camera: true,
      voice_copilots_reach_runs: false,
    });
    render(<CallDetectionSettingsCard />);
    expect(await screen.findByText(/Runs in this version of Desktop don.t use this list yet\./)).toBeTruthy();
  });
});
