import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PairingConfirm, pairingQuestion, type PairingPrompt } from "./PairingConfirm";

afterEach(cleanup);

const prompt: PairingPrompt = {
  status: "pending_confirm",
  request_id: "req-1",
  host: "https://app.openadapt.ai",
  workspace: null,
  account: null,
  already_paired: false,
  current_host: null,
};

describe("PairingConfirm", () => {
  it("names the target host and says the workspace isn't known yet", () => {
    const text = pairingQuestion(prompt);
    expect(text).toContain("app.openadapt.ai");
    expect(text).toMatch(/can't show which workspace/);
    expect(text).not.toMatch(/replaces/);
  });

  it("names the workspace and account when the engine reports them", () => {
    const text = pairingQuestion({ ...prompt, workspace: "Clinic A", account: "pat" });
    expect(text).toContain("(workspace Clinic A, account pat)");
    expect(text).not.toMatch(/can't show/);
  });

  it("says the link replaces the current pairing, even on the same host", () => {
    const text = pairingQuestion({
      ...prompt,
      already_paired: true,
      current_host: "https://app.openadapt.ai",
    });
    expect(text).toContain(
      "This computer is already connected to app.openadapt.ai. Allowing replaces that connection.",
    );
  });

  it("warns about replacing even when the current host is unknown", () => {
    const text = pairingQuestion({ ...prompt, already_paired: true });
    expect(text).toMatch(/already connected to OpenAdapt Cloud\. Allowing replaces/);
  });

  it("sends Allow with the request id it showed, and Not now without one", () => {
    const onAllow = vi.fn();
    const onDeny = vi.fn();
    render(<PairingConfirm prompt={prompt} onAllow={onAllow} onDeny={onDeny} />);
    expect(screen.getByRole("alertdialog")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Not now" }));
    expect(onDeny).toHaveBeenCalledTimes(1);
    expect(onAllow).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Allow" }));
    expect(onAllow).toHaveBeenCalledWith("req-1");
  });
});
