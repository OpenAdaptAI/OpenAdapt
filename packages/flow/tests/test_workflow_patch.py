"""Review a synthetic recording without changing the trace or its parent."""

import json

import pytest
from pydantic import ValidationError

from openadapt_flow.compiler import compile_recording
from openadapt_flow.compiler.distill import distill_recording, propose_cleanup
from openadapt_flow.compiler.patch import (
    AddGuard,
    AddReadbackCheck,
    CollapseBacktrack,
    KeepStep,
    MarkSave,
    ParameterizeLiteral,
    PatchCandidate,
    PruneStep,
    WorkflowPatch,
    apply_patch,
    recording_sha256,
)
from openadapt_flow.ir import (
    ActionKind,
    Guard,
    Postcondition,
    PostconditionKind,
    Predicate,
    PredicateKind,
    Step,
    Workflow,
    lift_to_program,
)
from openadapt_flow.narration import Narration, NarrationLine
from openadapt_flow.qualification import init_project, workflow_contract_sha256
from openadapt_flow.qualification.models import EnvironmentBoundary
from tests.test_distill import A, B, C, _recording
from tests.test_risk import _click_step


def click(name, role="button"):
    return dict(
        kind="click",
        x=30,
        y=20,
        structural={
            "role": role,
            "name": name,
            "selector": "#" + name.lower().replace(" ", "-"),
        },
    )


def test_recording_digest_uses_the_same_root_as_the_file_listing(tmp_path):
    rec = _recording(tmp_path, [(click("Reports"), A, B)])
    alias = rec / ".." / rec.name
    assert recording_sha256(alias) == recording_sha256(rec)


def test_messy_recording_to_candidate(tmp_path):
    rec = _recording(
        tmp_path,
        [
            (click("Medications", "tab"), A, B),
            (click("Close"), B, A),
            (click("Orders", "tab"), A, C),
            (click("Date", "textbox"), C, B),
            (dict(kind="type", text="2026-12-18", field_label="Date"), B, C),
            (dict(kind="hotkey", key="a", modifiers=["Control"]), C, B),
            (dict(kind="type", text="2026-12-28", field_label="Date"), B, C),
            (click("Allergies", "tab"), C, A),
            (click("Close"), A, C),
            (click("Pend"), C, B),
        ],
    )
    before = recording_sha256(rec)
    proposals = propose_cleanup(rec)
    assert [(p.kind, p.events) for p in proposals] == [
        ("tab_backtrack", (0, 1)),
        ("overwrite_input", (4, 5, 6)),
        ("protected_read_only_check", (7, 8)),
    ]
    assert proposals[1].keep == (5, 6)
    assert proposals[-1].advisory_only
    assert not distill_recording(rec, tmp_path / "distilled").dropped
    base = compile_recording(rec, tmp_path / "bundle", name="ekg_pend_order")
    parent = base.model_dump_json()
    patch = WorkflowPatch.for_workflow(
        base,
        (
            CollapseBacktrack(step_ids=("step_000", "step_001")),
            PruneStep(step_id="step_004"),
            KeepStep(step_id="step_007"),
            AddReadbackCheck(step_id="step_009", expected_text="Unsigned draft"),
        ),
        recording=rec,
    )
    encoded = patch.model_dump_json()
    assert json.loads(encoded)["schema"] == "openadapt.workflow-patch/v1"
    assert "2026" not in encoded
    assert WorkflowPatch.model_validate_json(encoded) == patch
    candidate = apply_patch(base, patch, recording=rec)
    assert (
        candidate.requires_requalification
        and candidate.workflow_contract_sha256 is None
    )
    draft = candidate.workflow
    assert [step.id for step in draft.steps] == [
        f"step_{i:03d}" for i in (2, 3, 5, 6, 7, 8, 9)
    ]
    assert draft.steps[3].text == "2026-12-28"
    assert draft.steps[-1].risk == "irreversible"
    assert draft.steps[-1].expect[-1].exact
    assert workflow_contract_sha256(draft) != workflow_contract_sha256(base)
    assert (
        PatchCandidate.model_validate_json(
            candidate.model_dump_json()
        ).workflow.model_dump()
        == draft.model_dump()
    )
    assert (
        apply_patch(base, patch, recording=rec).workflow.model_dump()
        == draft.model_dump()
    )
    assert draft.manifest is None and base.model_dump_json() == parent
    assert recording_sha256(rec) == before
    (rec / "frames/0000_after.png").write_bytes(C)
    with pytest.raises(ValueError, match="Stale"):
        apply_patch(base, patch, recording=rec)


@pytest.mark.parametrize(
    "label",
    ["Allergies", "Acknowledge alert", "OK", "Wrong patient", "Review prior report"],
)
def test_read_and_alert_paths_survive_identical_frames(tmp_path, label):
    rec = _recording(
        tmp_path,
        [
            (click("Details"), A, B),
            (click(label), B, A),
            (click("Close"), A, A),
        ],
    )
    assert not distill_recording(rec, tmp_path / "out").dropped
    assert any(p.kind == "protected_read_only_check" for p in propose_cleanup(rec))


def test_narration_and_closed_modal_are_only_suggestions(tmp_path):
    rec = _recording(
        tmp_path,
        [
            (click("Picker"), A, B),
            (dict(kind="key", key="Escape"), B, A),
            (click("Inventory", "tab"), A, B),
        ],
    )
    narration = Narration(
        lines=[
            NarrationLine(t_start=1, t_end=2, text="Oops wrong tab", step_id="step_002")
        ]
    )
    (rec / "narration.json").write_text(narration.model_dump_json(by_alias=True))
    assert [p.kind for p in propose_cleanup(rec)] == [
        "modal_cancel_pair",
        "narrated_mistake_candidate",
    ]
    assert not distill_recording(rec, tmp_path / "out").dropped
    assert "Oops" not in (tmp_path / "out/distill.json").read_text()


def test_no_overwrite_without_matching_field_and_full_selection(tmp_path):
    rec = _recording(
        tmp_path,
        [
            (dict(kind="type", field_label="A", text="1"), A, B),
            (dict(kind="hotkey", key="Control+A"), B, A),
            (dict(kind="type", field_label="B", text="2"), A, B),
        ],
    )
    assert propose_cleanup(rec) == []


def test_parameter_guard_save_and_exact_readback():
    original = Workflow(
        name="inventory",
        steps=[
            Step(id="input", action=ActionKind.TYPE, text="blue", intent="type blue"),
            _click_step("Finish", "Finish"),
        ],
    )
    patch = WorkflowPatch.for_workflow(
        original,
        (
            ParameterizeLiteral(
                step_id="input", name="color", kind="enum", choices=("blue", "green")
            ),
            AddGuard(step_id="input", text="Inventory"),
            MarkSave(step_id="s"),
            AddReadbackCheck(step_id="s", expected_text="Stored"),
        ),
    )
    draft = apply_patch(original, patch).workflow
    assert draft.steps[0].guard.on_unmet == "halt"
    assert draft.steps[0].text is None and draft.steps[0].param == "color"
    assert (
        draft.param_specs["color"].example is None
        and draft.param_specs["color"].required
    )
    assert draft.steps[1].risk == "irreversible" and draft.steps[1].expect[0].exact
    with pytest.raises(ValidationError):
        patch.ops[0].name = "other"
    with pytest.raises(ValidationError):
        WorkflowPatch.model_validate_json(
            patch.model_dump_json().replace('"ops":', '"approved":true,"ops":')
        )
    with pytest.raises(ValueError, match="Stale"):
        apply_patch(draft, patch)


@pytest.mark.parametrize(
    "protection",
    ["identity", "context", "target", "alert", "guard", "readback", "write", "read"],
)
def test_no_patch_can_remove_a_check(protection):
    step = _click_step("Open", "Details")
    if protection == "identity":
        step.identity_armed = True
    elif protection == "context":
        step.anchor.context_text = "Record 01"
    elif protection == "target":
        step.target_param = "record_id"
    elif protection == "alert":
        step.anchor.ocr_text = "Allergies"
    elif protection == "guard":
        step.guard = Guard(
            predicate=Predicate(kind=PredicateKind.TEXT_PRESENT, text="Ready")
        )
    elif protection == "readback":
        step.expect = [Postcondition(kind=PostconditionKind.TEXT_PRESENT, text="Saved")]
    elif protection == "read":
        step = Step(id="s", intent="Value", action=ActionKind.EXTRACT)
    else:
        step.anchor.ocr_text = "Pend"
    base = Workflow(
        name="sample",
        steps=[
            step,
            Step(id="other", action=ActionKind.SCROLL, intent="Scroll"),
            Step(id="end", action=ActionKind.WAIT, intent="Wait"),
        ],
    )
    for op in (PruneStep(step_id="s"), CollapseBacktrack(step_ids=("s", "other"))):
        with pytest.raises(ValueError, match="protected"):
            apply_patch(base, WorkflowPatch.for_workflow(base, (op,)))


def test_requalification_even_for_keep_and_stale_revision_refused():
    base = Workflow(name="sample", steps=[_click_step("Save", "Save")])
    project = init_project(
        base,
        environment=EnvironmentBoundary(
            target_kind="web",
            application="Synthetic",
            application_version="1",
            environment_digest="f" * 64,
            runtime_version="1",
        ),
    )
    patch = WorkflowPatch.for_workflow(base, (KeepStep(step_id="s"),))
    result = apply_patch(base, patch)
    assert (
        result.workflow.qualification.previous_revision_sha256
        == project.revision_digest()
    )
    assert result.workflow.qualification.revision == project.revision + 1
    assert (
        result.workflow.qualification.last_certification is None
        and result.requires_requalification
    )
    project.revision += 1
    with pytest.raises(ValueError, match="Stale"):
        apply_patch(base, patch)


def test_conflicts_focus_and_graph_edits_are_refused():
    base = Workflow(
        name="sample",
        steps=[
            _click_step("Focus", "Field"),
            Step(id="input", action=ActionKind.TYPE, intent="Enter", text="1"),
        ],
    )
    prune = PruneStep(step_id="s")
    with pytest.raises(ValueError, match="focus"):
        apply_patch(base, WorkflowPatch.for_workflow(base, (prune,)))
    with pytest.raises(ValueError, match="Conflicting"):
        apply_patch(
            base, WorkflowPatch.for_workflow(base, (KeepStep(step_id="s"), prune))
        )
    base.program = lift_to_program(base)
    with pytest.raises(ValueError, match="linear"):
        apply_patch(base, WorkflowPatch.for_workflow(base, (prune,)))


def test_new_save_cannot_lose_the_following_visual_check():
    save = _click_step("Finish", "Finish")
    check = _click_step("View", "Details")
    check.id = "next"
    check.expect = [Postcondition(kind=PostconditionKind.REGION_STABLE)]
    base = Workflow(name="sample", steps=[save, check])
    patch = WorkflowPatch.for_workflow(
        base, (PruneStep(step_id=check.id), MarkSave(step_id=save.id))
    )
    with pytest.raises(ValueError, match="protected"):
        apply_patch(base, patch)
