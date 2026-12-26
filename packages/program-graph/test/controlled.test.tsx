import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  EvidenceLanes,
  ProgramMap,
  ProgramWorkbench,
  StepInspector,
  StopRules,
  traceStateFromPlayhead,
  deriveDisplayGraph,
  type Playhead,
} from "../src/index.js";
import { processRecords, referral } from "./fixtures.js";

afterEach(cleanup);

function referralFoldTitle(id: string): string {
  const group = referral.folds.groups.find((group) => group.id === id);
  if (!group?.title) throw new Error(`Missing fixture fold title: ${id}`);
  return group.title;
}

describe("host-driven workbench", () => {
  it("a controlled selection follows the host, and clicks report through onSelect", () => {
    const onSelect = vi.fn();
    const { rerender } = render(<ProgramWorkbench spec={processRecords} selectedId="write_update" onSelect={onSelect} />);
    expect(screen.getByLabelText("Selected program step").textContent).toContain("Write declared update");
    fireEvent.click(screen.getByRole("button", { name: /For each record/ }));
    expect(onSelect).toHaveBeenCalledWith("for_each_record", "user");
    // The host has not changed selectedId yet, so the inspector stays put.
    expect(screen.getByLabelText("Selected program step").textContent).toContain("Write declared update");
    rerender(<ProgramWorkbench spec={processRecords} selectedId="for_each_record" onSelect={onSelect} />);
    expect(screen.getByLabelText("Selected program step").textContent).toContain("For each record");
  });

  it("a controlled cursor drives the trace, and the player reports moves", () => {
    function Host() {
      const [cursor, setCursor] = useState(0);
      return (
        <>
          <output data-testid="cursor">{cursor}</output>
          <ProgramWorkbench spec={referral.spec} folds={referral.folds} trace={referral.trace} cursor={cursor} onCursorChange={setCursor} iterationNoun="referral" />
        </>
      );
    }
    render(<Host />);
    fireEvent.click(screen.getByRole("button", { name: "Step forward" }));
    expect(screen.getByTestId("cursor").textContent).toBe("1");
    expect(screen.getByText("Referral 1 of 4")).toBeTruthy();
  });

  it("a playhead without a trace lights the step, the loop's return and the stop", () => {
    const at = (playhead: Playhead) =>
      render(<ProgramWorkbench spec={referral.spec} folds={referral.folds} stopExits={referral.folds.stops} playhead={playhead} />);
    const { container, unmount } = at({ node: "for_each", iteration: 2, status: "running" });
    expect(screen.getByRole("button", { name: /^step 01/ }).getAttribute("data-run")).toBe("active");
    expect(container.querySelector('.opg-edges g[data-back-edge="true"][data-run="latest"]')).toBeTruthy();
    unmount();
    const stopped = at({ node: "for_each::s::step_039", iteration: 4, status: "stopped", reason: "A matching chart exists." });
    expect(screen.getByRole("button", { name: /Steps 29–30/ }).getAttribute("data-run")).toBe("halted");
    expect(stopped.container.querySelector('.opg-edges g[data-kind="exception"][data-run="latest"]')).toBeTruthy();
    expect(screen.getByLabelText("Selected program step").textContent).toContain("A matching chart exists.");
  });

  it("traceStateFromPlayhead marks earlier steps reached", () => {
    const display = deriveDisplayGraph(referral.spec, { folds: referral.folds });
    const state = traceStateFromPlayhead(display.spec, { node: "for_each::s::step_020", iteration: 1, status: "running" }, display.ownerOf);
    expect(state.nodes.get("section:fields-step_000")?.status).toBe("done");
    expect(state.nodes.get("section:fields-step_015")?.status).toBe("active");
    expect(state.nodes.has("section:fields-step_030")).toBe(false);
  });

  it("can drop the chrome: no title bar, tabs, player or inspector", () => {
    const { container } = render(<ProgramMap spec={referral.spec} folds={referral.folds} trace={referral.trace} />);
    expect(container.querySelector(".opg-topbar")).toBeNull();
    expect(container.querySelector(".opg-player")).toBeNull();
    expect(screen.queryByRole("tablist")).toBeNull();
    expect(screen.queryByRole("tabpanel")).toBeNull();
    expect(screen.queryByLabelText("Selected program step")).toBeNull();
    // Seven cards, and the stop card the trace ends on.
    expect(container.querySelectorAll(".opg-node").length).toBe(8);
  });

  it("renders the inspector, the evidence lanes and the stop rules on their own", () => {
    render(<StepInspector spec={referral.spec} folds={referral.folds} nodeId="for_each::s::step_040" plainStopRules />);
    expect(screen.getByLabelText("Selected program step").textContent).toContain(referralFoldTitle("section:save-step_039"));
    expect(screen.getByText("Stops if reading the saved record back doesn’t confirm it.")).toBeTruthy();
    cleanup();
    render(<EvidenceLanes spec={processRecords} />);
    expect(screen.getByRole("table")).toBeTruthy();
    cleanup();
    render(<StopRules spec={referral.spec} trace={referral.trace} plainStopRules />);
    expect(screen.getByText(/this run stopped at step 29/)).toBeTruthy();
  });

  it("uses the declared fold title even when it differs from every member title", () => {
    const group = {
      id: "review-record-changes",
      title: "Review queued changes",
      nodes: ["open_record", "write_update"],
    };
    const folds = { groups: [group] };
    for (const node of processRecords.nodes!.filter((node) => group.nodes.includes(node.id))) {
      expect(node.title).not.toBe(group.title);
    }
    render(<ProgramWorkbench spec={processRecords} folds={folds} initialSelectedId={group.id} />);
    const card = screen.getByRole("button", { name: `Steps 03–04, 2 steps: ${group.title}.` });
    expect(card.getAttribute("aria-pressed")).toBe("true");
    expect(card.getAttribute("tabindex")).toBe("0");
    expect(within(screen.getByLabelText("Selected program step")).getByRole("heading", { name: group.title })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show the 2 steps" }));
    const member = screen.getByRole("button", { name: /^step 03, action: Open current record/ });
    expect(member.getAttribute("aria-pressed")).toBe("true");
    expect(document.activeElement).toBe(member);
    fireEvent.click(screen.getByRole("button", { name: `Fold into “${group.title}”` }));
    expect(screen.getByRole("button", { name: `Steps 03–04, 2 steps: ${group.title}.` }).getAttribute("aria-pressed")).toBe("true");

    cleanup();
    const onSelect = vi.fn();
    render(<StepInspector spec={processRecords} folds={folds} nodeId="write_update" onSelect={onSelect} />);
    expect(within(screen.getByLabelText("Selected program step")).getByRole("heading", { name: group.title })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show the 2 steps" }));
    expect(onSelect.mock.calls).toEqual([["open_record", "user"]]);
  });
});

describe("numbering", () => {
  it("numbers only the actions 1 to 29 and labels the loop", () => {
    render(<ProgramWorkbench spec={referral.spec} folds={referral.folds} numbering="actions" trace={referral.trace} initialCursor={referral.trace.events.length} />);
    expect(screen.getByRole("button", { name: /^loop: / }).textContent).toContain("LOOP");
    const firstTitle = referralFoldTitle("section:fields-step_000");
    const saveTitle = referralFoldTitle("section:save-step_039");
    expect(screen.getByRole("button", { name: (name) => name.startsWith(`Steps 01–06, 6 steps · 3 fields: ${firstTitle}.`) })).toBeTruthy();
    const save = screen.getByRole("button", { name: (name) => name.startsWith(`Steps 28–29, 2 steps · reads the record back: ${saveTitle}.`) });
    expect(save.getAttribute("data-run")).toBe("halted");
    fireEvent.click(screen.getByRole("tab", { name: "Stop rules" }));
    expect(screen.getByText(/this run stopped at step 28/)).toBeTruthy();
  });

  it("keeps Desktop's numbering by default", () => {
    render(<ProgramWorkbench spec={processRecords} />);
    expect(screen.getByRole("button", { name: /^step 02, loop: For each record/ })).toBeTruthy();
  });
});
