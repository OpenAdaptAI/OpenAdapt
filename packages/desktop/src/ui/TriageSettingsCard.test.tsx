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
    model: "muse-glimmer-1.5:30b",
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
      models: ["muse-glimmer-1.5:30b", "qwen4:35b-a3b", "gemma4:12b"],
      error: null,
    });

    render(<TriageSettingsCard />);
    expect(await screen.findByDisplayValue("http://127.0.0.1:11434/v1")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText(/Connected to http:\/\/127\.0\.0\.1:11434\/v1/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "gemma4:12b" }));
    expect(screen.getByDisplayValue("gemma4:12b")).toBeTruthy();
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

  it("tests the values in the form, not the saved ones", async () => {
    vi.mocked(engineInvoke).mockResolvedValue({
      ok: true,
      reachable: false,
      base_url: "https://models.example/v1",
      models: [],
      error: "No answer.",
    });
    render(<TriageSettingsCard />);
    expect(await screen.findByText("Request triage model")).toBeTruthy();
    await screen.findByDisplayValue("http://127.0.0.1:11434/v1");
    fireEvent.click(screen.getByLabelText(/Strict local only/));
    fireEvent.change(screen.getByLabelText("Model endpoint URL"), {
      target: { value: "https://models.example/v1" },
    });
    fireEvent.change(screen.getByLabelText("BYO API key (optional)"), {
      target: { value: "typed-value" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    await waitFor(() =>
      expect(engineInvoke).toHaveBeenCalledWith(CMD.TEST_TRIAGE_CONNECTION, {
        base_url: "https://models.example/v1",
        strict_local: false,
        api_key: "typed-value",
      }),
    );
    // Scrubbing isn't a choice.
    expect(screen.getByText(/always replaces emails/)).toBeTruthy();
    expect(screen.queryByLabelText(/Scrub/)).toBeNull();
  });

  it("detects hardware, shows recommended models, and requires explicit confirmation before downloading", async () => {
    vi.mocked(engineInvoke)
      .mockResolvedValueOnce({
        ok: true,
        hardware: {
          os_name: "Windows",
          arch: "amd64",
          ram_total_gb: 32,
          ram_available_gb: 22,
          ram_source: "psutil",
          unified_memory: false,
          gpu_name: "RTX 4090",
          gpu_vram_gb: 24,
          gpu_source: "nvml",
          effective_accelerator_gb: 24,
          disk_free_gb: 150,
          disk_path: "C:\\Users\\mo\\.ollama",
          disk_source: "shutil_disk_usage",
        },
        catalog_version: 20261228,
        ollama_reachable: true,
        installed_models: [],
        recommendations: [
          {
            id: "muse-glimmer-1.5-30b",
            name: "Muse Glimmer 1.5 (30B)",
            family: "muse-glimmer",
            license: "Apache-2.0",
            ollama_tag: "muse-glimmer-1.5:30b",
            download_gb: 19,
            min_vram_gb: 22,
            min_unified_ram_gb: 32,
            min_cpu_ram_gb: 48,
            context_tokens: 1000000,
            capabilities: ["triage", "json_tools"],
            summary: "Top local model",
            fit: "fits",
            fit_reason: "Fits 24 GB GPU VRAM (RTX 4090).",
            installed: false,
            recommended: true,
          },
        ],
        download_job: {
          active: false,
          job_id: null,
          model_id: null,
          ollama_tag: null,
          status: "idle",
          completed_bytes: 0,
          total_bytes: 0,
          percent: 0,
          configured: false,
          error: null,
        },
      })
      .mockResolvedValueOnce({
        ok: true,
        job: {
          active: false,
          job_id: "pull-1234",
          model_id: "muse-glimmer-1.5-30b",
          ollama_tag: "muse-glimmer-1.5:30b",
          status: "ready",
          completed_bytes: 1000,
          total_bytes: 1000,
          percent: 100,
          configured: true,
          error: null,
        },
      });

    render(<TriageSettingsCard />);
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Find a model for this PC",
      }),
    );
    expect(await screen.findByText(/Muse Glimmer 1.5 \(30B\)/)).toBeTruthy();

    fireEvent.click(
      screen.getByRole("button", { name: "Download and configure" }),
    );
    expect(
      await screen.findByText(/Download muse-glimmer-1\.5:30b\?/),
    ).toBeTruthy();
    expect(engineInvoke).not.toHaveBeenCalledWith(
      CMD.START_MODEL_DOWNLOAD,
      expect.anything(),
    );

    fireEvent.click(screen.getByRole("button", { name: "Download" }));
    await waitFor(() =>
      expect(engineInvoke).toHaveBeenCalledWith(CMD.START_MODEL_DOWNLOAD, {
        model_id: "muse-glimmer-1.5-30b",
        acknowledged_download: true,
        allow_registry_in_strict_local: true,
      }),
    );
  });
});
