"""Human review of proposed detours on the recording the JIT draft compiled."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openadapt_flow.compiler.distill import _load, _plan, _sor_unchanged
from openadapt_flow.compiler.patch import (
    CollapseBacktrack,
    PruneStep,
    WorkflowPatch,
    apply_patch,
    recording_sha256,
)
from openadapt_flow.ir import Workflow
from openadapt_flow.jit.lifecycle import AdmissionError
from openadapt_flow.narration import step_id_for_event


def detours(recording: Path) -> list[dict[str, Any]]:
    """Only propose intact agent spans with unchanged record snapshots.

    Use the compiled copy's numbers. Original numbers can refer to other
    clicks once the automatic rules have run.
    """
    events = _load(recording)
    by_id = {e["i"]: e for e in events}
    if len(by_id) != len(events):
        raise AdmissionError("Ambiguous event numbers in the compiled recording")
    proposals = []
    for proposal in _plan(recording, events)[1]:
        if proposal.kind != "undone_detour" or proposal.keep:
            continue
        if all(
            by_id[i].get("actor") == "agent" and _sor_unchanged(by_id[i])
            for i in proposal.events
        ):
            proposals.append([step_id_for_event(i) for i in proposal.events])
    if not proposals:
        return []
    digest = recording_sha256(recording)
    return [{"recording_sha256": digest, "steps": span} for span in proposals]


def reviewed_draft(
    workflow: Workflow, candidate: dict[str, Any], proposal: dict[str, Any]
) -> Workflow:
    """Apply one exact, explicitly reviewed span. All other patch rules still apply."""
    recording = Path(candidate["compiled_recording"])
    if proposal not in detours(recording):
        raise AdmissionError("Expected an unchanged proposed detour")
    step_ids = proposal["steps"]
    draft = workflow.model_copy(deep=True)
    # The named reviewer has classified these exact unlabelled clicks as
    # detours. This decision never changes the risk of a retained step.
    for step in draft.steps:
        if step.id in step_ids and step.risk_review_required:
            if step.action.value != "click" or step.risk != "reversible":
                raise AdmissionError("Only a reversible click can be reviewed here")
            step.risk_review_required = False
    op = (
        PruneStep(step_id=step_ids[0])
        if len(step_ids) == 1
        else CollapseBacktrack(step_ids=tuple(step_ids))
    )
    try:
        patch = WorkflowPatch.for_workflow(draft, (op,), recording=recording)
        if patch.base_recording_sha256 != proposal["recording_sha256"]:
            raise AdmissionError("Changed recording")
        return apply_patch(draft, patch, recording=recording).workflow
    except ValueError as exc:
        raise AdmissionError(str(exc)) from exc
