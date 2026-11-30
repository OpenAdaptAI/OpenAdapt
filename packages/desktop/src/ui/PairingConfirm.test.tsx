import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  PairingConfirm,
  PairingSwitch,
  keepLabel,
  pairingQuestion,
  shortId,
  switchLabel,
  switchQuestion,
  type PairingPrompt,
  type PairingSwitchPrompt,
} from "./PairingConfirm";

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
    expect(text).toMatch(/shows which workspace this link belongs to after you allow it/);
    expect(text).not.toMatch(/already connected/);
  });

  it("names the workspace and account when the engine reports them", () => {
    const text = pairingQuestion({ ...prompt, workspace: "Clinic A", account: "pat" });
    expect(text).toContain("(workspace Clinic A, account pat)");
    expect(text).not.toMatch(/after you allow it/);
  });

  it("says the current pairing stays unless the person switches, even on the same host", () => {
    const text = pairingQuestion({
      ...prompt,
      already_paired: true,
      current_host: "https://app.openadapt.ai",
    });
    expect(text).toContain(
      "This computer is already connected to app.openadapt.ai. Your connection stays as it is unless you then choose Switch.",
    );
  });

  it("says the computer is paired even when the current host is unknown", () => {
    const text = pairingQuestion({ ...prompt, already_paired: true });
    expect(text).toMatch(/already connected to OpenAdapt Cloud\. Your connection stays/);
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

const switchPrompt: PairingSwitchPrompt = {
  status: "pending_switch",
  request_id: "sw-1",
  host: "https://app.openadapt.ai",
  workspace: { id: "6f9d2c1e-0b7a-4c3e-9a51-2d8f4b6e7a10", name: "Northside Clinic" },
  account: { email: "pat@example.com" },
  same_workspace: false,
  already_paired: true,
  current_host: "https://app.openadapt.ai",
  current_workspace: { id: "11111111-2222-4333-8444-555555555555", name: "Current Clinic" },
};

describe("PairingSwitch", () => {
  it("names the new and the current workspace and the account", () => {
    const text = switchQuestion(switchPrompt);
    expect(text).toContain(
      "workspace Northside Clinic (ID 6f9d2c1e) as pat@example.com on app.openadapt.ai",
    );
    expect(text).toContain(
      "connected to Current Clinic (ID 11111111). Switching replaces that connection.",
    );
    expect(text).not.toMatch(/also named/);
  });

  it("labels the buttons Switch to <new> and Keep <current>, with account and ID", () => {
    const onSwitch = vi.fn();
    const onKeep = vi.fn();
    render(<PairingSwitch prompt={switchPrompt} onSwitch={onSwitch} onKeep={onKeep} />);
    fireEvent.click(screen.getByRole("button", { name: "Keep Current Clinic (ID 11111111)" }));
    expect(onKeep).toHaveBeenCalledTimes(1);
    expect(onSwitch).not.toHaveBeenCalled();
    fireEvent.click(
      screen.getByRole("button", {
        name: "Switch to Northside Clinic (pat@example.com, ID 6f9d2c1e)",
      }),
    );
    expect(onSwitch).toHaveBeenCalledWith("sw-1");
  });

  it("says outright when a different workspace has the current one's name", () => {
    // Whoever creates a code picks its workspace name, so "Acme" can be anyone's.
    const lookalike: PairingSwitchPrompt = {
      ...switchPrompt,
      workspace: { id: "22222222-3333-4444-8555-666666666666", name: "Acme" },
      account: { email: "ops@example.com" },
      current_workspace: { id: "11111111-2222-4333-8444-555555555555", name: "Acme" },
      same_workspace: false,
      same_name: true,
    };
    const text = switchQuestion(lookalike);
    expect(text).toContain("This is a different workspace that is also named Acme.");
    expect(text).toContain("connected to Acme (ID 11111111)");
    expect(text).toContain("workspace Acme (ID 22222222) as ops@example.com");
    // The two buttons can't read alike.
    expect(switchLabel(lookalike)).toBe("Switch to Acme (ops@example.com, ID 22222222)");
    expect(keepLabel(lookalike)).toBe("Keep Acme (ID 11111111)");
    expect(switchLabel(lookalike)).not.toBe(keepLabel(lookalike).replace("Keep", "Switch to"));

    // The genuinely same workspace reads differently and shows the same ID.
    const same = {
      ...lookalike,
      workspace: lookalike.current_workspace!,
      same_workspace: true,
      same_name: false,
    };
    expect(switchQuestion(same)).toContain("already uses Acme (ID 11111111)");
    expect(switchQuestion(same)).not.toMatch(/different workspace/);
  });

  it("marks a question that comes right after two different links", () => {
    expect(switchQuestion({ ...switchPrompt, after_conflict: true })).toContain(
      "Two different connect links arrived a moment ago.",
    );
    expect(pairingQuestion({ ...prompt, after_conflict: true })).toContain(
      "Continue only if you just opened your own link again.",
    );
    expect(pairingQuestion(prompt)).not.toMatch(/arrived a moment ago/);
  });

  it("shortens a workspace ID to its first 8 characters", () => {
    expect(shortId("6f9d2c1e-0b7a-4c3e-9a51-2d8f4b6e7a10")).toBe("6f9d2c1e");
  });

  it("says when the current workspace wasn't recorded, and when nothing is paired", () => {
    const unknown = { ...switchPrompt, current_workspace: null };
    expect(switchQuestion(unknown)).toMatch(/workspace OpenAdapt didn't record/);
    expect(keepLabel(unknown)).toBe("Keep current connection");
    const fresh = { ...switchPrompt, already_paired: false, current_workspace: null };
    expect(keepLabel(fresh)).toBe("Don't connect");
    expect(switchQuestion(fresh)).not.toMatch(/replaces/);
  });
});
