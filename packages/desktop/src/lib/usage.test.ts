import { beforeEach, describe, expect, it, vi } from "vitest";

const invoke = vi.hoisted(() => vi.fn());
vi.mock("@tauri-apps/api/core", () => ({ invoke }));

import { recordWindowEvent } from "./usage";

describe("recordWindowEvent", () => {
  // Braces matter: Vitest calls whatever this returns after each test.
  beforeEach(() => {
    invoke.mockReset();
  });

  it("sends the screen's fixed name and nothing else", () => {
    invoke.mockResolvedValue({ ok: true });
    recordWindowEvent({ event: "view_navigated", view: "run" });
    expect(invoke).toHaveBeenCalledWith("engine_invoke", {
      cmd: "record_window_event",
      params: { event: "view_navigated", view: "run" },
    });
  });

  it("stays quiet when the engine is down", async () => {
    invoke.mockImplementation(async () => {
      throw new Error("offline");
    });
    expect(() => recordWindowEvent({ event: "update_clicked" })).not.toThrow();
    await vi.waitFor(() => expect(invoke).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
});
