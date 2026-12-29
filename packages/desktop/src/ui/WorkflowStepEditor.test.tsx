import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

vi.mock("../lib/engine", async (importOriginal) => {
  const original = await importOriginal<typeof import("../lib/engine")>();
  return { ...original, engineTry: vi.fn(), engineInvoke: vi.fn() };
});

import { CMD, engineInvoke } from "../lib/engine";
import { WorkflowStepEditor, type CleanupProposal } from "./WorkflowStepEditor";

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

const step = (id: string, index: number, text: string, extra = {}) => ({
  id, index, text, protected: false, badge: null, refusal: "", ...extra,
});

function proposal(extra: Partial<CleanupProposal> = {}): CleanupProposal {
  return {
    ok: true,
    workflow_id: "wf-1",
    editable: true,
    reason: "",
    steps: [
      step("s0", 0, "Click Shelves"),
      step("s1", 1, "Click Close"),
      step("s2", 2, "Type the due date"),
      step("s3", 3, "Click Review warnings", { protected: true, badge: "check", refusal: "protected" }),
      step("s4", 4, "Click Save", { protected: true, badge: "approval", refusal: "protected" }),
      step("s5", 5, "Click Orders", { refusal: "a later step needs it" }),
    ],
    suggestions: [
      {
        id: "c1", kind: "backtrack", why: "Opened a tab and came straight back.",
        step_ids: ["s0", "s1"], advisory: false,
        op: { op: "collapse_backtrack", step_ids: ["s0", "s1"] }, refusal: "",
      },
      {
        id: "c2", kind: "retype", why: "The value was typed again later.",
        step_ids: ["s2"], advisory: false, op: { op: "prune_step", step_id: "s2" }, refusal: "",
      },
      {
        id: "c3", kind: "pause", why: "A long pause here.",
        step_ids: ["s5"], advisory: true, op: null, refusal: "",
      },
    ],
    base: { schema: "patch/v1", base_contract_sha256: "abc" },
    has_recording: true,
    ...extra,
  };
}

async function open(answer: unknown = proposal(), onCandidate = vi.fn()) {
  vi.mocked(engineInvoke).mockResolvedValueOnce(answer);
  render(<WorkflowStepEditor workflowId="wf-1" onCandidate={onCandidate} />);
  expect(engineInvoke).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Edit recorded steps" }));
  await waitFor(() =>
    expect(engineInvoke).toHaveBeenCalledWith(CMD.PROPOSE_WORKFLOW_CLEANUP, { workflow_id: "wf-1" }),
  );
  await waitFor(() => expect(screen.queryByText("Reading the steps…")).toBeNull());
  return onCandidate;
}

const button = (name: string | RegExp) => screen.getByRole("button", { name }) as HTMLButtonElement;
const saveButton = () => button("Save candidate & re-check");

it("lists the steps, badges protected ones and won't prune them", async () => {
  await open();
  const rows = within(screen.getAllByRole("list")[1]).getAllByRole("listitem");
  expect(rows).toHaveLength(6);
  expect(within(rows[3]).getByText("Check")).toBeTruthy();
  expect(within(rows[4]).getByText("Needs approval")).toBeTruthy();
  expect(button("Prune step 4: Click Review warnings").disabled).toBe(true);
  expect(button("Prune step 5: Click Save").disabled).toBe(true);
  expect(screen.getByText("This step checks something, so it can't be removed.")).toBeTruthy();
  // Not a gate, but Flow still refuses it, so its reason shows.
  expect(button("Prune step 6: Click Orders").disabled).toBe(true);
  expect(screen.getByText("Can't be removed: a later step needs it")).toBeTruthy();
  expect(button("Prune step 1: Click Shelves").disabled).toBe(false);
  expect(saveButton().disabled).toBe(true);
});

it("saves the chosen edits as a candidate and opens it", async () => {
  const onCandidate = await open();
  fireEvent.click(screen.getByRole("checkbox", { name: "Collapse detour: remove these 2 steps" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Prune: remove this step" }));
  expect(screen.getByText("Removes 3 of 6 steps.")).toBeTruthy();
  expect(onCandidate).not.toHaveBeenCalled();

  vi.mocked(engineInvoke).mockResolvedValueOnce({ ok: true, candidate_id: "wf-1-v2" });
  fireEvent.click(saveButton());
  await waitFor(() => expect(onCandidate).toHaveBeenCalledWith("wf-1-v2"));
  expect(engineInvoke).toHaveBeenLastCalledWith(CMD.APPLY_WORKFLOW_PATCH, {
    workflow_id: "wf-1",
    patch: {
      schema: "patch/v1",
      base_contract_sha256: "abc",
      ops: [
        { op: "collapse_backtrack", step_ids: ["s0", "s1"] },
        { op: "prune_step", step_id: "s2" },
      ],
    },
  });
});

it("keeps a step again, which undoes a collapsed detour", async () => {
  await open();
  const detour = screen.getByRole("checkbox", { name: /Collapse detour/ }) as HTMLInputElement;
  fireEvent.click(detour);
  fireEvent.click(button("Keep step 1: Click Shelves"));
  expect(detour.checked).toBe(false);
  expect(saveButton().disabled).toBe(true);

  fireEvent.click(button("Prune step 1: Click Shelves"));
  fireEvent.click(button("Keep step 1: Click Shelves"));
  expect(saveButton().disabled).toBe(true);
});

it("shows the exact refusal and stays on this version", async () => {
  const refusal = "cannot prune a step that a later check depends on: s2";
  const onCandidate = await open();
  fireEvent.click(button("Prune step 3: Type the due date"));
  vi.mocked(engineInvoke).mockResolvedValueOnce({ ok: false, error: refusal });
  fireEvent.click(saveButton());
  expect(await screen.findByText(refusal)).toBeTruthy();
  expect(screen.getByText(/step 3: Type the due date\. Nothing was saved\./)).toBeTruthy();
  expect(onCandidate).not.toHaveBeenCalled();
  expect(saveButton().disabled).toBe(false);
});

it("explains steps that can't be edited, and an engine that can't edit", async () => {
  await open(proposal({ editable: false, reason: "This workflow branches.", steps: [], suggestions: [] }));
  expect(screen.getByText("This workflow branches.")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Save candidate/ })).toBeNull();
  cleanup();
  vi.resetAllMocks();

  await open({ ok: false, workflow_id: "wf-1", error: "This version can't edit steps yet." });
  expect(screen.getByText("This version can't edit steps yet.")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Save candidate/ })).toBeNull();
});

it("says which steps nobody has reviewed and opens the place to do it", async () => {
  vi.mocked(engineInvoke).mockResolvedValueOnce(
    proposal({
      steps: [step("s0", 0, "Click Shelves", { protected: true, badge: "unreviewed", refusal: "protected" })],
      suggestions: [],
    }),
  );
  const onReview = vi.fn();
  render(<WorkflowStepEditor workflowId="wf-1" onReview={onReview} onCandidate={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "Edit recorded steps" }));
  expect(await screen.findByText("1 of 1 steps aren't reviewed yet")).toBeTruthy();
  expect(screen.getByText("Not reviewed")).toBeTruthy();
  expect(button("Prune step 1: Click Shelves").disabled).toBe(true);
  fireEvent.click(button("Review these steps"));
  expect(onReview).toHaveBeenCalled();
});
