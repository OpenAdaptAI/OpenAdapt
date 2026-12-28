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
import { TriageSettingsCard } from "./TriageSettingsCard";

beforeEach(() => {
  vi.mocked(engineTry).mockResolvedValue({
    base_url: "http://127.0.0.1:11434/v1",
    model: "qwen2.5:14b",
    strict_local: true,
    scrub_remote: true,
    has_api_key: false,
  });
  vi.mocked(engineInvoke).mockReset();
});

afterEach(cleanup);

describe("TriageSettingsCard", () => {
  it("loads local Ollama defaults and tests connection to show detected models", async () => {
    vi.mocked(engineInvoke).mockResolvedValueOnce({
      ok: true,
      reachable: true,
      base_url: "http://127.0.0.1:11434/v1",
      models: ["qwen2.5:14b", "llama3.2:latest"],
      error: null,
    });

    render(<TriageSettingsCard />);
    expect(await screen.findByDisplayValue("http://127.0.0.1:11434/v1")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText(/Connected to http:\/\/127\.0\.0\.1:11434\/v1/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "llama3.2:latest" }));
    expect(screen.getByDisplayValue("llama3.2:latest")).toBeTruthy();
  });

  it("saves updated settings via SET_TRIAGE_CONFIG", async () => {
    vi.mocked(engineInvoke).mockResolvedValueOnce({
      ok: true,
      base_url: "http://127.0.0.1:8080/v1",
      model: "gemma3:12b",
      strict_local: true,
      scrub_remote: true,
      has_api_key: false,
    });

    render(<TriageSettingsCard />);
    fireEvent.click(await screen.findByRole("button", { name: "Local llama.cpp" }));
    fireEvent.change(screen.getByLabelText("Model name"), {
      target: { value: "gemma3:12b" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save model settings" }));

    await waitFor(() =>
      expect(engineInvoke).toHaveBeenCalledWith(CMD.SET_TRIAGE_CONFIG, {
        base_url: "http://127.0.0.1:8080/v1",
        model: "gemma3:12b",
        strict_local: true,
        scrub_remote: true,
      }),
    );
    expect(await screen.findByText(/Saved local\/BYO model settings/)).toBeTruthy();
  });
});
