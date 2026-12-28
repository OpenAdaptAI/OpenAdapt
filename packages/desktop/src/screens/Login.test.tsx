import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { Login } from "./Login";

vi.mock("../lib/engine", () => ({
  CMD: { LOGIN_BROWSER: "login_browser", LOGIN_PASTE: "login_paste" },
  engineInvoke: vi.fn(),
  openExternal: vi.fn(),
}));

afterEach(() => {
  cleanup();
});

it("opens the local cockpit without requiring Cloud authentication", () => {
  const onLocal = vi.fn();
  render(<Login onAuthed={() => {}} onLocal={onLocal} />);

  fireEvent.click(
    screen.getByRole("button", { name: "Continue without an account" }),
  );

  expect(onLocal).toHaveBeenCalledOnce();
});

it("masks the Cloud access token input by default with an accessible show/hide toggle", () => {
  render(<Login onAuthed={() => {}} onLocal={() => {}} />);

  const input = screen.getByPlaceholderText("oai_ingest_…") as HTMLInputElement;
  expect(input.type).toBe("password");
  expect(input.autocomplete).toBe("off");
  expect(input.getAttribute("spellcheck")).toBe("false");

  const toggle = screen.getByRole("button", {
    name: "Show Cloud access token",
  });
  expect(toggle.getAttribute("aria-pressed")).toBe("false");

  fireEvent.click(toggle);
  expect(input.type).toBe("text");
  expect(
    screen
      .getByRole("button", { name: "Hide Cloud access token" })
      .getAttribute("aria-pressed"),
  ).toBe("true");

  fireEvent.click(
    screen.getByRole("button", { name: "Hide Cloud access token" }),
  );
  expect(input.type).toBe("password");
});
