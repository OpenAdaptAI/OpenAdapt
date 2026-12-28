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
});
