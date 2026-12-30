"""A cleanup proposal cannot silently remove a consultation or write."""

import pytest

from openadapt_flow.ir import ActionKind, Step, Workflow
from openadapt_flow.jit import AdmissionError
from openadapt_flow.jit.cleanup import detours, reviewed_draft
from tests.test_distill import A, B, _recording


def _trace(root, **changes):
    event = {"kind": "click", "actor": "agent", "sor_before": [], "sor_after": []}
    focus = {**event, "structural": {"role": "textbox", "name": "Note"}}
    return _recording(root, [(focus, A, B), ({**event, **changes}, B, A)])


@pytest.mark.parametrize(
    "changes",
    [
        {"actor": "human"},
        {"sor_after": [{"id": 1}]},
        {"ocr_text": "Allergies"},
        {"structural": {"name": "Sign"}},
        {"read_gate": True},
        {"identity_armed": True},
    ],
)
def test_no_jit_proposal_for_protected_or_human_events(tmp_path, changes):
    assert detours(_trace(tmp_path, **changes)) == []


def test_review_checks_recording_and_compiled_guards(tmp_path):
    recording = _trace(tmp_path)
    [proposal] = detours(recording)
    assert proposal["steps"] == ["step_001"]
    workflow = Workflow(
        name="synthetic",
        steps=[
            Step(id="step_000", action=ActionKind.CLICK, intent="Focus"),
            Step(
                id="step_001",
                action=ActionKind.CLICK,
                intent="Check Allergies",
                risk_review_required=True,
            ),
        ],
    )
    candidate = {"compiled_recording": str(recording), "cleanup": [proposal]}
    with pytest.raises(AdmissionError, match="protected"):
        reviewed_draft(workflow, candidate, proposal)
    assert workflow.steps[1].risk_review_required
    (recording / "frames" / "0001_before.png").write_bytes(A)
    with pytest.raises(AdmissionError, match="unchanged proposed detour"):
        reviewed_draft(workflow, candidate, proposal)
