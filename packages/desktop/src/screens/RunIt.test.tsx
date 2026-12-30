import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

vi.mock("../lib/engine", async (importOriginal) => {
  const original = await importOriginal<typeof import("../lib/engine")>();
  return { ...original, engineTry: vi.fn(), engineInvoke: vi.fn() };
});

import { CMD, engineInvoke, engineTry } from "../lib/engine";
import type { IntentProposal } from "../lib/proposals";
import { RunIt } from "./RunIt";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const TARGET = { backend: "web", url: "https://emr.example.test" };

function engine(readiness: "ready" | "checking" = "ready", switchState?: string) {
  vi.mocked(engineTry).mockImplementation(async (command, _params, fallback) => {
    if (command === CMD.GET_APPROVAL_MODE && switchState) {
      return { ok: true, workflow_id: "wf-1", state: switchState, blockers: [] };
    }
    if (command === CMD.GET_WORKFLOWS) {
      return [{ id: "wf-1", name: "Add a claim note", steps: 4, readiness, blocked: false }];
    }
    if (command === CMD.GET_TASK_INPUTS) {
      return {
        ok: true,
        workflow_id: "wf-1",
        inputs: [
          { name: "member_id", type: "string", secret: false, required: true, example: "M-1", choices: [] },
          { name: "note", type: "string", secret: false, required: true, example: "Reviewed", choices: [] },
        ],
        target: TARGET,
      };
    }
    return fallback;
  });
}

function item(position: number, execution: string, transaction: string, result: string, nothingWritten: boolean) {
  return {
    ok: true,
    item: {
      item_id: `item-${position}`,
      batch_id: "b",
      workflow_id: "wf-1",
      position,
      label: "",
      status: result === "done_checked" ? "done" : "open",
      result,
      nothing_written: nothingWritten,
      execution_outcome: execution,
      transaction_outcome: transaction,
      actions: [],
    },
  };
}

async function paste(text: string) {
  const box = await screen.findByLabelText("Paste rows from a spreadsheet or a list");
  fireEvent.change(box, { target: { value: text } });
}

it("runs each item through the engine with its own values and the recorded app", async () => {
  engine();
  vi.mocked(engineInvoke)
    .mockResolvedValueOnce(item(0, "VERIFIED", "VERIFIED", "done_checked", false))
    .mockResolvedValueOnce(item(1, "HALTED", "HALTED_BEFORE_EFFECT", "stopped_before_saving", true))
    .mockResolvedValueOnce(item(2, "VERIFIED", "VERIFIED", "done_checked", false));
  render(<RunIt workflowId="wf-1" onCheck={() => {}} onNeedsYou={() => {}} onResults={() => {}} />);

  await paste("member_id,note\nM-1,Reviewed\nM-2,Reviewed\nM-3,Called\nM-4,");
  expect(await screen.findByText(/4 items. 3 ready/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Run 3 items" }));

  expect(await screen.findByText("Finished this list")).toBeTruthy();
  expect(engineInvoke).toHaveBeenCalledTimes(3);
  expect(vi.mocked(engineInvoke).mock.calls[0]).toEqual([
    CMD.RUN_ITEM,
    expect.objectContaining({
      workflow_id: "wf-1",
      inputs: { member_id: "M-1", note: "Reviewed" },
      target: TARGET,
      position: 0,
    }),
  ]);
  // A stop that wrote nothing goes to Needs you and the list moves on.
  expect(vi.mocked(engineInvoke).mock.calls[2][1]).toEqual(
    expect.objectContaining({ inputs: { member_id: "M-3", note: "Called" } }),
  );
  expect(screen.getByText(/2 items done and checked. 1 item needs you. 1 item didn't run./)).toBeTruthy();
});

it("stops the list when a save may have gone through", async () => {
  engine();
  vi.mocked(engineInvoke)
    .mockResolvedValueOnce(item(0, "HALTED", "RECONCILIATION_REQUIRED", "check_record", false))
    .mockResolvedValue(item(1, "VERIFIED", "VERIFIED", "done_checked", false));
  render(<RunIt workflowId="wf-1" onCheck={() => {}} onNeedsYou={() => {}} onResults={() => {}} />);

  await paste("member_id,note\nM-1,Reviewed\nM-2,Reviewed");
  fireEvent.click(await screen.findByRole("button", { name: "Run 2 items" }));

  expect(await screen.findByText(/may have gone through/)).toBeTruthy();
  expect(engineInvoke).toHaveBeenCalledTimes(1);
  expect(screen.getAllByText("Check the record").length).toBeGreaterThan(0);
});

it("sends an unchecked workflow to Check it first", async () => {
  engine("checking");
  const onCheck = vi.fn();
  render(<RunIt workflowId="wf-1" onCheck={onCheck} onNeedsYou={() => {}} onResults={() => {}} />);

  await paste("member_id,note\nM-1,Reviewed");
  expect(await screen.findByText("Check this workflow first")).toBeTruthy();
  expect((screen.getByRole("button", { name: "Run 1 item" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Check it" }));
  await waitFor(() => expect(onCheck).toHaveBeenCalledWith("wf-1"));
});

it("never runs a finished list again; the next step is a new list", async () => {
  engine();
  vi.mocked(engineInvoke)
    .mockResolvedValueOnce(item(0, "VERIFIED", "VERIFIED", "done_checked", false))
    .mockResolvedValueOnce(item(1, "HALTED", "RECONCILIATION_REQUIRED", "check_record", false));
  render(<RunIt workflowId="wf-1" onCheck={() => {}} onNeedsYou={() => {}} onResults={() => {}} />);

  await paste("member_id,note\nM-1,Reviewed\nM-2,Reviewed\nM-3,Reviewed");
  fireEvent.click(await screen.findByRole("button", { name: "Run 3 items" }));
  expect(await screen.findByText("Finished this list")).toBeTruthy();

  // The item the list never reached says so, and nothing offers to run the
  // same items again: item 1 is already saved.
  expect(screen.getByText("Not run")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /^Run \d/ })).toBeNull();
  // The "All ready" line describes a list before it runs, not after.
  expect(screen.queryByText(/All ready/)).toBeNull();
  const box = screen.getByLabelText("Paste rows from a spreadsheet or a list") as HTMLTextAreaElement;
  expect(box.disabled).toBe(true);

  fireEvent.click(screen.getByRole("button", { name: "Start a new list" }));
  expect(box.value).toBe("");
  expect(box.disabled).toBe(false);
  expect(engineInvoke).toHaveBeenCalledTimes(2);
});

it("with the switch on, stops the list at the first item that needs a person", async () => {
  engine("ready", "on");
  vi.mocked(engineInvoke)
    .mockResolvedValueOnce(item(0, "VERIFIED", "VERIFIED", "done_checked", false))
    .mockResolvedValueOnce(item(1, "HALTED", "HALTED_BEFORE_EFFECT", "stopped_before_saving", true))
    .mockResolvedValue(item(2, "VERIFIED", "VERIFIED", "done_checked", false));
  render(<RunIt workflowId="wf-1" onCheck={() => {}} onNeedsYou={() => {}} onResults={() => {}} />);

  expect(await screen.findByText(/^Only problems come to you\./)).toBeTruthy();
  await paste("member_id,note\nM-1,Reviewed\nM-2,Reviewed\nM-3,Called");
  fireEvent.click(await screen.findByRole("button", { name: "Run 3 items" }));

  expect(await screen.findByText(/Item 2 needs you, so OpenAdapt stopped the list there/)).toBeTruthy();
  // Even a stop that wrote nothing stops the list in this mode.
  expect(engineInvoke).toHaveBeenCalledTimes(2);
  expect(screen.getByText("Not run")).toBeTruthy();
});

it.each([
  ["a takeover", { halt_kind: "human_yield" }, {}, /You moved the mouse or typed/],
  ["a call", { halt_kind: "call_pause" }, {}, /A microphone or call was active/],
  ["a safety halt", {}, { safety_halt: true }, /couldn't safely go on with this item/],
])("stops the list after %s, though nothing was saved", async (_name, extra, runReport, note) => {
  engine();
  const stopped = item(0, "HALTED", "HALTED_BEFORE_EFFECT", "stopped_before_saving", true);
  vi.mocked(engineInvoke)
    .mockResolvedValueOnce({
      ...stopped,
      item: { ...stopped.item, ...extra },
      report: runReport,
    })
    .mockResolvedValue(item(1, "VERIFIED", "VERIFIED", "done_checked", false));
  render(<RunIt workflowId="wf-1" onCheck={() => {}} onNeedsYou={() => {}} onResults={() => {}} />);

  await paste("member_id,note\nM-1,Reviewed\nM-2,Reviewed");
  fireEvent.click(await screen.findByRole("button", { name: "Run 2 items" }));

  expect(await screen.findByText(note)).toBeTruthy();
  expect(engineInvoke).toHaveBeenCalledTimes(1);
  expect(screen.getByText("Not run")).toBeTruthy();
});

it("with the switch on in Cloud but not used here, runs the list as before", async () => {
  engine("ready", "not_used_here");
  vi.mocked(engineInvoke)
    .mockResolvedValueOnce(item(0, "HALTED", "HALTED_BEFORE_EFFECT", "stopped_before_saving", true))
    .mockResolvedValueOnce(item(1, "VERIFIED", "VERIFIED", "done_checked", false));
  render(<RunIt workflowId="wf-1" onCheck={() => {}} onNeedsYou={() => {}} onResults={() => {}} />);

  await paste("member_id,note\nM-1,Reviewed\nM-2,Reviewed");
  fireEvent.click(await screen.findByRole("button", { name: "Run 2 items" }));

  expect(await screen.findByText("Finished this list")).toBeTruthy();
  expect(engineInvoke).toHaveBeenCalledTimes(2);
  expect(screen.queryByText(/Only problems come to you/)).toBeNull();
});

it("sends an empty optional field as an empty value, never leaving it to the recording", async () => {
  vi.mocked(engineTry).mockImplementation(async (command, _params, fallback) => {
    if (command === CMD.GET_WORKFLOWS) {
      return [{ id: "wf-1", name: "Add a claim note", steps: 4, readiness: "ready", blocked: false }];
    }
    if (command === CMD.GET_TASK_INPUTS) {
      return {
        ok: true,
        workflow_id: "wf-1",
        inputs: [
          { name: "member_id", type: "string", secret: false, required: true, example: "M-1", choices: [] },
          { name: "note", type: "string", secret: false, required: false, example: "Reviewed", choices: [] },
        ],
        target: TARGET,
      };
    }
    return fallback;
  });
  vi.mocked(engineInvoke).mockResolvedValueOnce(item(0, "VERIFIED", "VERIFIED", "done_checked", false));
  render(<RunIt workflowId="wf-1" onCheck={() => {}} onNeedsYou={() => {}} onResults={() => {}} />);

  fireEvent.click(await screen.findByRole("button", { name: "Type one" }));
  fireEvent.change(await screen.findByLabelText("Member ID"), { target: { value: "M-7" } });
  fireEvent.click(await screen.findByRole("button", { name: "Run 1 item" }));

  await waitFor(() => expect(engineInvoke).toHaveBeenCalledTimes(1));
  expect(vi.mocked(engineInvoke).mock.calls[0][1]).toEqual(
    expect.objectContaining({ inputs: { member_id: "M-7", note: "" } }),
  );
});

it("stops the list when nobody approved a save in time", async () => {
  engine();
  const waited = item(0, "HALTED", "HALTED_BEFORE_EFFECT", "stopped_before_saving", true);
  (waited.item as Record<string, unknown>).approval = {
    validated: true,
    mode: "each_item",
    decision: "approval_required",
    reason: null,
    needs_person: true,
    counts_toward_problems: false,
    switch_off_reason: null,
    failed_check: null,
    post_checks: { verified: false, whole_run_clean: false },
    saves_without_person: 0,
  };
  vi.mocked(engineInvoke).mockResolvedValueOnce(waited);
  render(<RunIt workflowId="wf-1" onCheck={() => {}} onNeedsYou={() => {}} onResults={() => {}} />);

  expect(await screen.findByText(/Before each save, it shows you the filled form/)).toBeTruthy();
  await paste("member_id,note\nM-1,Reviewed\nM-2,Reviewed");
  fireEvent.click(await screen.findByRole("button", { name: "Run 2 items" }));

  expect(await screen.findByText(/Nobody approved the save for item 1 in time/)).toBeTruthy();
  expect(engineInvoke).toHaveBeenCalledTimes(1);
});

const PROPOSAL: IntentProposal = {
  proposal_id: "proposal-1",
  workflow_id: "wf-1",
  workflow_name: "Add a claim note",
  params: { member_id: "M-77", copies: 2 },
  authority: "commit_final",
  source: "agent_request",
  record_sha256: null,
  expires_at: new Date(Date.now() + 900_000).toISOString(),
};

/** The engine's answers for a workflow with these inputs and fixed values. */
function inputsEngine(names: string[], fixed: Record<string, string> = {}) {
  engine();
  const base = vi.mocked(engineTry).getMockImplementation()!;
  vi.mocked(engineTry).mockImplementation(async (command, params, fallback) =>
    command === CMD.GET_TASK_INPUTS
      ? {
          ok: true,
          workflow_id: "wf-1",
          inputs: names.map((name) => ({
            name, type: "string", secret: false, required: true, example: "", choices: [],
          })),
          target: TARGET,
          fixed_values: fixed,
        }
      : base(command, params, fallback),
  );
}

function open(change: Partial<IntentProposal> = {}) {
  return render(
    <RunIt
      workflowId="wf-1"
      proposal={{ ...PROPOSAL, ...change }}
      onCheck={() => {}}
      onNeedsYou={() => {}}
      onResults={() => {}}
    />,
  );
}

async function runButton() {
  const button = (await screen.findByRole("button", { name: "Run 1 item" })) as HTMLButtonElement;
  await waitFor(() => expect(button.disabled).toBe(false));
  return button;
}

it("shows a proposal's exact values, starts nothing by itself, and starts it by its id", async () => {
  // The region is fixed in Check it, so the ordinary form wouldn't ask for it.
  inputsEngine(["member_id", "region"], { region: "East" });
  vi.mocked(engineInvoke).mockResolvedValue(item(0, "VERIFIED", "VERIFIED", "done_checked", false));
  open({ params: { member_id: "M-77", region: "East" } });

  const button = await runButton();
  const values = screen.getByRole("list", { name: "Values this run will use" });
  expect(values.textContent).toContain("M-77");
  expect(values.textContent).toContain("East (same on every item)");
  expect(engineInvoke).not.toHaveBeenCalled();

  fireEvent.click(button);
  await waitFor(() => expect(engineInvoke).toHaveBeenCalledTimes(1));
  expect(engineInvoke).toHaveBeenCalledWith(
    CMD.RUN_ITEM,
    expect.objectContaining({
      proposal_id: "proposal-1",
      inputs: { member_id: "M-77", region: "East" },
    }),
  );

  // The next list is the person's own and never carries the used proposal.
  fireEvent.click(await screen.findByRole("button", { name: "Start a new list" }));
  expect(await screen.findByLabelText("Paste rows from a spreadsheet or a list")).toBeTruthy();
});

it.each([
  { name: "no inputs at all", names: [], fixed: {}, params: {} },
  {
    name: "only fixed inputs",
    names: ["region"],
    fixed: { region: "East" },
    params: { region: "East" },
  },
])("lets the person run a proposal with $name", async ({ names, fixed, params }) => {
  inputsEngine(names, fixed as Record<string, string>);
  vi.mocked(engineInvoke).mockResolvedValue(item(0, "VERIFIED", "VERIFIED", "done_checked", false));
  open({ params: params as Record<string, string> });
  const button = await runButton();
  expect(engineInvoke).not.toHaveBeenCalled();
  fireEvent.click(button);
  await waitFor(() =>
    expect(engineInvoke).toHaveBeenCalledWith(
      CMD.RUN_ITEM,
      expect.objectContaining({ proposal_id: "proposal-1", inputs: params }),
    ),
  );
});

it("asks which record is open, and lets the person correct it", async () => {
  engine();
  vi.mocked(engineInvoke)
    .mockResolvedValueOnce({
      ok: false,
      pre_action_refusal: true,
      proposal_open: true,
      error: "That isn't the record this was proposed for, so nothing started.",
    })
    .mockResolvedValueOnce(item(0, "VERIFIED", "VERIFIED", "done_checked", false));
  open({ record_sha256: "a1b2c3d4".padEnd(64, "0") });
  const button = (await screen.findByRole("button", { name: "Run 1 item" })) as HTMLButtonElement;
  const record = await screen.findByLabelText("Which record is open now?");
  expect(button.disabled).toBe(true);

  fireEvent.change(record, { target: { value: "Order 7" } });
  fireEvent.click(await runButton());
  expect((await screen.findByRole("alert")).textContent).toContain("isn't the record");
  expect(vi.mocked(engineInvoke).mock.calls[0][1]).toMatchObject({ open_record: "Order 7" });

  fireEvent.change(record, { target: { value: "Order 1042" } });
  fireEvent.click(await runButton());
  expect(await screen.findByText("All done and checked")).toBeTruthy();
});

it("stops offering Run when the proposal expires on this screen", async () => {
  engine();
  open({ expires_at: new Date(Date.now() + 300).toISOString() });
  expect(await screen.findByText("This proposal expired")).toBeTruthy();
  const button = screen.getByRole("button", { name: "Run 1 item" }) as HTMLButtonElement;
  expect(button.disabled).toBe(true);
});

it("closes the proposal before its values can be edited", async () => {
  engine();
  vi.mocked(engineInvoke).mockResolvedValue({ ok: true, proposals: [] });
  open();
  expect(screen.queryByDisplayValue("M-77")).toBeNull();
  fireEvent.click(
    await screen.findByRole("button", { name: "Close the proposal and edit the values" }),
  );
  expect(await screen.findByDisplayValue("M-77")).toBeTruthy();
  expect(engineInvoke).toHaveBeenCalledWith(CMD.DISMISS_INTENT_PROPOSAL, {
    proposal_id: "proposal-1",
  });
});

it.each([
  {
    name: "a checked save",
    answer: item(0, "VERIFIED", "VERIFIED", "done_checked", false),
    says: /All done and checked/,
  },
  {
    name: "a save that may have gone through",
    answer: { ok: false, pre_action_refusal: true, error: "The save may have gone through." },
    says: /may have gone through/,
  },
])("says nothing has run only until the run starts: $name", async ({ answer, says }) => {
  engine();
  let finish: (result: unknown) => void = () => {};
  vi.mocked(engineInvoke).mockReturnValueOnce(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  open();
  const button = await runButton();
  expect(screen.getByText(/Nothing has run/)).toBeTruthy();

  fireEvent.click(button);
  expect(await screen.findByText(/^Running:/)).toBeTruthy();
  expect(screen.queryByText(/Nothing has run/)).toBeNull();

  finish(answer);
  expect((await screen.findAllByText(says)).length).toBeGreaterThan(0);
  expect(await screen.findByRole("button", { name: "Start a new list" })).toBeTruthy();
  expect(screen.queryByText(/Nothing has run/)).toBeNull();
});

it("says nothing has run again when the record wasn't confirmed", async () => {
  engine();
  vi.mocked(engineInvoke).mockResolvedValueOnce({
    ok: false,
    pre_action_refusal: true,
    proposal_open: true,
    error: "That isn't the record this was proposed for, so nothing started.",
  });
  open({ record_sha256: "a1b2c3d4".padEnd(64, "0") });
  fireEvent.change(await screen.findByLabelText("Which record is open now?"), {
    target: { value: "Order 7" },
  });
  fireEvent.click(await runButton());
  expect(await screen.findByRole("alert")).toBeTruthy();
  expect(screen.getByText(/Nothing has run/)).toBeTruthy();
});
