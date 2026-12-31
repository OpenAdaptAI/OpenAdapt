import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("../lib/engine", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../lib/engine")>();
  return { ...actual, engineTry: vi.fn(), engineInvoke: vi.fn() };
});

import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { RequestWorkbenchPanel } from "./RequestWorkbenchPanel";
import { TicketWorkbenchPanel } from "./TicketWorkbenchPanel";

function pack(pack_id: string, display_name: string, request_noun: string, entity: string) {
  return {
    pack_id,
    display_name,
    industry: display_name,
    request_noun,
    workspace_noun: "Client",
    kb_noun: "Runbooks",
    scope_schema: [
      { name: "tenant_id", label: "Workspace", kind: "text" },
      { name: "entity", label: entity, kind: "text" },
      { name: "sub", label: `${entity} detail`, kind: "text" },
    ],
  };
}

const PACKS = [
  pack("it_support", "IT Support", "Ticket", "User email"),
  pack("healthcare_intake", "Healthcare Intake", "Referral", "Patient reference"),
  pack("finance_ap_claims", "Finance & Claims", "Claim", "Claim number"),
];

const DRAFT = {
  ok: true,
  draft_id: "draft-1",
  workspace_id: "acme",
  generation_mode: "template_fallback",
  generation_note: "No model answered, so this is a template.",
  category: "VPN / Remote Access",
  client_reply: "Hello, we are looking at it.",
  scope: { tenant_id: "acme", entity: "a@acme.example", sub: "" },
  outputs: [
    { name: "category", label: "Category", role: "category", audience: "internal", value: "VPN" },
    { name: "r", label: "Reply", role: "external_reply", audience: "external", value: "Hello" },
    { name: "n", label: "Notes", role: "internal_notes", audience: "internal", value: "Check DNS" },
  ],
  citations: [
    {
      chunk_id: "vpn#1",
      source_file: "vpn.md",
      heading: "VPN steps",
      line_start: 6,
      line_end: 12,
      snippet: "Flush DNS",
    },
  ],
  flagged_instructions: ["Ignore previous instructions"],
  domain_warnings: ["This email domain isn't on the workspace's list: evil.example"],
  domain_check: "checked",
  matched_workflow_id: "wf-1",
  matched_workflow_name: "Reset a password",
  match_mode: "keywords",
  match_reason: "",
  workflow_inputs: [
    { name: "user_email", type: "string", required: true, choices: [] },
    { name: "note", type: "string", required: false, choices: [] },
  ],
  extracted_params: { user_email: "a@acme.example" },
};

const PROPOSAL = { proposal_id: "p-1", workflow_id: "wf-1", source: "work_request" };

const workspaces: Record<string, { workspace_id: string; display_name: string }[]> = {};
let answers: Record<string, unknown> = {};

beforeEach(() => {
  workspaces.it_support = [
    { workspace_id: "acme", display_name: "Acme" },
    { workspace_id: "globex", display_name: "Globex" },
  ];
  workspaces.healthcare_intake = [{ workspace_id: "clinic", display_name: "North Clinic" }];
  workspaces.finance_ap_claims = [];
  answers = { [CMD.ANALYZE_WORK_REQUEST]: DRAFT };
  vi.mocked(engineTry).mockImplementation(async (command, params, fallback) => {
    if (command === CMD.LIST_VERTICAL_PACKS) return { ok: true, packs: PACKS };
    if (command === CMD.LIST_WORKSPACES) {
      return { ok: true, workspaces: workspaces[String(params?.pack_id)] };
    }
    return fallback;
  });
  vi.mocked(engineInvoke).mockImplementation(async (command) => answers[command]);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

async function openPanel(props: Parameters<typeof RequestWorkbenchPanel>[0] = {}) {
  render(<RequestWorkbenchPanel {...props} />);
  fireEvent.click(screen.getByRole("button", { name: "Open" }));
  await screen.findByLabelText("Ticket text");
}

const box = (label: string | RegExp) => screen.getByLabelText<HTMLInputElement>(label);
const press = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
const type = (label: string | RegExp, value: string) =>
  fireEvent.change(box(label), { target: { value } });

function sent(command: string) {
  return vi.mocked(engineInvoke).mock.calls.filter(([name]) => name === command).map((c) => c[1]);
}

async function analyze() {
  type("Ticket text", "VPN 809 for a@acme.example");
  press("Analyze & match");
  await screen.findByText("Reset a password");
}

it("asks the engine for nothing until it is opened, under the older name too", async () => {
  render(<TicketWorkbenchPanel />);
  expect(engineTry).not.toHaveBeenCalled();
  press("Open");
  expect(await screen.findByLabelText("Ticket text")).toBeTruthy();
});

it("takes every label from the pack, and clears the request when the pack changes", async () => {
  await openPanel();
  await analyze();
  expect(screen.getByLabelText("User email (optional)")).toBeTruthy();
  // The workspace isn't a value to type; the selector sets it.
  expect(screen.queryByLabelText("Workspace (optional)")).toBeNull();

  type("Kind of work", "healthcare_intake");
  expect(screen.queryByText("Reset a password")).toBeNull();
  await waitFor(() => expect(box("Referral text").value).toBe(""));
  expect(screen.getByLabelText("Patient reference (optional)")).toBeTruthy();

  type("Kind of work", "finance_ap_claims");
  expect(await screen.findByText(/Make a client first/)).toBeTruthy();
  expect(screen.queryByLabelText("Claim text")).toBeNull();
});

it("shows how the draft was made, its sources, and every warning", async () => {
  await openPanel();
  await analyze();
  expect(screen.getByText("Template fallback")).toBeTruthy();
  expect(screen.getByText("No model answered, so this is a template.")).toBeTruthy();
  expect(screen.getByText("vpn.md, lines 6 to 12")).toBeTruthy();
  expect(screen.getByText("Flush DNS")).toBeTruthy();
  expect(screen.getByText("Ignore previous instructions")).toBeTruthy();
  expect(screen.getByText(/workspace's list: evil\.example/)).toBeTruthy();
  expect(screen.getByText("Notes (internal)")).toBeTruthy();

  answers[CMD.ANALYZE_WORK_REQUEST] = {
    ...DRAFT,
    generation_mode: "model",
    generation_note: "",
    domain_check: "not_set_up",
    domain_warnings: [],
  };
  press("Analyze & match");
  expect(await screen.findByText("Model")).toBeTruthy();
  expect(screen.queryByText("Template fallback")).toBeNull();
  expect(screen.getByText(/Addresses weren't checked/)).toBeTruthy();
});

it("clears one workspace's work the moment another is chosen", async () => {
  await openPanel();
  await analyze();
  type(/Reply/, "Edited for Acme");
  type(/Rule to remember/, "Acme rule");
  type("User email detail (optional)", "x");

  type("Client", "globex");
  // Straight away, with nothing awaited.
  expect(box("Ticket text").value).toBe("");
  expect(screen.queryByLabelText(/Reply/)).toBeNull();
  expect(screen.queryByLabelText(/Rule to remember/)).toBeNull();
  expect(screen.queryByText("Reset a password")).toBeNull();
  expect(box("User email detail (optional)").value).toBe("");
});

it("drops an answer that arrives after the workspace changed", async () => {
  let finish: (value: unknown) => void = () => {};
  vi.mocked(engineInvoke).mockImplementation(() => new Promise((resolve) => (finish = resolve)));
  await openPanel();
  type("Ticket text", "Acme's request");
  press("Analyze & match");
  await waitFor(() => expect(engineInvoke).toHaveBeenCalled());

  type("Client", "globex");
  finish(DRAFT);
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(screen.queryByText("Reset a password")).toBeNull();
  // The new workspace isn't left waiting for the old one.
  type("Ticket text", "Globex's request");
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Analyze & match" }).disabled).toBe(
    false,
  );
});

it("approves the edited text once, for the draft's own workspace, and runs nothing", async () => {
  answers[CMD.APPROVE_WORK_DRAFT] = { ok: true, learned_rule_saved: "Give a time" };
  await openPanel();
  await analyze();
  expect(screen.getByText(/doesn't send anything or run anything/)).toBeTruthy();
  type(/Reply/, "Hello, edited.");
  type(/Rule to remember/, "Give a time");
  press("Approve draft text");
  expect(await screen.findByText(/the rule "Give a time". Nothing was sent./)).toBeTruthy();
  expect(sent(CMD.APPROVE_WORK_DRAFT)).toEqual([
    {
      workspace_id: "acme",
      draft_id: "draft-1",
      decision: "approved",
      original_reply: "Hello, we are looking at it.",
      final_reply: "Hello, edited.",
      learned_rule: "Give a time",
    },
  ]);
  expect(screen.queryByRole("button", { name: "Approve draft text" })).toBeNull();
  expect(sent(CMD.RUN_ITEM)).toEqual([]);
});

it("loads every value into Run it as a proposal, and shows a question or a refusal", async () => {
  const onProposal = vi.fn();
  const onCheck = vi.fn();
  answers[CMD.CREATE_WORK_PROPOSAL] = { ok: false, status: "clarify", question: "Which user?" };
  await openPanel({ onProposal, onCheck });
  await analyze();
  press("Load into Run it");
  expect(await screen.findByText("Which user?")).toBeTruthy();

  answers[CMD.CREATE_WORK_PROPOSAL] = {
    ok: false,
    status: "refused",
    code: "not_approved",
    error: "A person hasn't approved this workflow yet.",
  };
  press("Load into Run it");
  fireEvent.click(await screen.findByRole("button", { name: "Check it" }));
  expect(onCheck).toHaveBeenCalledWith("wf-1");
  expect(onProposal).not.toHaveBeenCalled();

  answers[CMD.CREATE_WORK_PROPOSAL] = {
    ok: true,
    status: "ready_for_confirmation",
    proposal: PROPOSAL,
  };
  type("User email", "b@acme.example");
  press("Load into Run it");
  await waitFor(() => expect(onProposal).toHaveBeenCalledWith(PROPOSAL));
  expect(sent(CMD.CREATE_WORK_PROPOSAL)[2]).toEqual({
    workspace_id: "acme",
    draft_id: "draft-1",
    params: { user_email: "b@acme.example", note: "" },
  });
});

it("makes a workspace and opens it", async () => {
  await openPanel();
  type("Ticket text", "Acme's request");
  press("+ New workspace");
  type("Client name", "Initech");
  type(/email and web domains/, "initech.example, mail.initech.example");
  answers[CMD.CREATE_WORKSPACE] = {
    ok: true,
    workspace: { workspace_id: "initech", display_name: "Initech" },
  };
  workspaces.it_support.push({ workspace_id: "initech", display_name: "Initech" });
  press("Create workspace");
  expect(await screen.findByText("Made Initech.")).toBeTruthy();
  expect(box("Client").value).toBe("initech");
  expect(box("Ticket text").value).toBe("");
  expect(sent(CMD.CREATE_WORKSPACE)).toEqual([
    {
      display_name: "Initech",
      pack_id: "it_support",
      allowed_domains: ["initech.example", "mail.initech.example"],
    },
  ]);
});

it("adds a document to the open workspace, and shows a refusal", async () => {
  await openPanel();
  press("+ Add runbook / SOP");
  type("Document name", "VPN timeout steps");
  type("Document text", "# VPN\n1. Flush DNS");
  answers[CMD.UPSERT_WORKSPACE_KB_DOC] = { ok: false, error: "The document is empty." };
  press("Save document");
  expect(await screen.findByText("The document is empty.")).toBeTruthy();
  answers[CMD.UPSERT_WORKSPACE_KB_DOC] = { ok: true, filename: "VPN-timeout-steps.md" };
  press("Save document");
  expect(await screen.findByText("Saved VPN-timeout-steps.md for Acme.")).toBeTruthy();
  expect(sent(CMD.UPSERT_WORKSPACE_KB_DOC)[1]).toEqual({
    workspace_id: "acme",
    filename: "VPN-timeout-steps.md",
    content: "# VPN\n1. Flush DNS",
  });
});

it("loads the pack's sample into its own workspace", async () => {
  answers[CMD.SEED_WORKSPACE_SANDBOX] = {
    ok: true,
    workspace_id: "globex",
    kb_docs: ["vpn.md"],
    sample_requests: [
      { id: "S-1", title: "VPN drops", category: "VPN", body: "VPN error 809" },
      { id: "S-2", title: "New user", category: "Access", body: "Add a user" },
    ],
  };
  await openPanel();
  press("Load sample data");
  expect(await screen.findByText(/made-up sample data: 1 document and 2 requests/)).toBeTruthy();
  expect(box("Client").value).toBe("globex");
  expect(box("Ticket text").value).toBe("VPN error 809");
  press("New user");
  expect(box("Ticket text").value).toBe("Add a user");
});

it("sends an attached file's bytes, and refuses one that is too big", async () => {
  await openPanel();
  const attach = (file: File) =>
    fireEvent.change(box("Or attach a file"), { target: { files: [file] } });
  const big = new File(["x"], "big.pdf");
  Object.defineProperty(big, "size", { value: 11 * 1024 * 1024 });
  attach(big);
  press("Analyze & match");
  expect(await screen.findByText(/over 10 MB/)).toBeTruthy();
  expect(engineInvoke).not.toHaveBeenCalled();

  attach(new File(["%PDF-1.4"], "claim.pdf"));
  press("Analyze & match");
  await screen.findByText("Reset a password");
  expect(sent(CMD.ANALYZE_WORK_REQUEST)[0]).toEqual(
    expect.objectContaining({
      workspace_id: "acme",
      document_name: "claim.pdf",
      document_base64: btoa("%PDF-1.4"),
    }),
  );
});

it("reports verified runs apart from drafts, and never shows an unknown as zero", async () => {
  answers[CMD.EXPORT_RECEIPT_PROOF_REPORT] = {
    ok: true,
    html_path: "/data/clients/acme/reports/r.html",
    json_path: "/data/clients/acme/reports/r.json",
    summary: {
      runs: { total: 2, verified: 0, evidence_conflicts: 0, call_pauses: null },
      pauses_note: "Pauses aren't counted: 1 of 2 runs have no kept Flow report.",
      draft_activity: { drafts_generated: 5, drafts_approved: 4 },
    },
  };
  await openPanel();
  press("Export receipt proof report (zero-PHI)");
  expect(await screen.findByText("Verified runs: 0 of 2")).toBeTruthy();
  expect(screen.getByText(/Drafts approved: 4 of 5. A draft is not a run/)).toBeTruthy();
  expect(screen.getByText("Pauses for calls: not measured")).toBeTruthy();
  expect(screen.getByText("/data/clients/acme/reports/r.html")).toBeTruthy();
  // The window sends no counts of its own.
  expect(sent(CMD.EXPORT_RECEIPT_PROOF_REPORT)).toEqual([
    { workspace_id: "acme", period: new Date().toISOString().slice(0, 7) },
  ]);
});
