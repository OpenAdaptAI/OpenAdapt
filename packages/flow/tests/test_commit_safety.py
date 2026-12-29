"""Synthetic commit controls, including clicks with only OCR evidence."""

import pytest

from openadapt_flow.approval_mode.gate import ApprovalGate, StepContext
from openadapt_flow.approval_mode.item_approval import ItemApprovalStore
from openadapt_flow.ir import StepResult, Workflow
from openadapt_flow.risk import infer_step_risk, is_write_shaped
from openadapt_flow.run_gate import is_consequential
from openadapt_flow.runtime.clinic_hooks import ClinicHooksConfig
from openadapt_flow.runtime.replayer import Replayer
from tests.test_clinic_runtime_wiring import (
    _FAKE_PNG_1,
    _FakeClinicBackend,
    _FakeVision,
    _NoModalReaderBackend,
    _OcrVision,
)
from tests.test_risk import _click_step


@pytest.mark.parametrize(
    "label",
    [
        "Order EKG",
        "Order",
        "Pend",
        "File to chart",
        "Route to cardiology",
        "Sign",
        "Submit order",
        "Prescribe",
        "Dispense",
        "Authorize",
        "Approve",
        "Finalize",
        "Post charge",
        "Commit",
        "Send Rx",
        "Place order",
        "Place orders",
        "Submit orders",
        "ePrescribe",
        "Wire",
        "Wire funds",
        "Wire transfer",
        "Send wire",
    ],
)
def test_commit_waits_for_its_own_answer(tmp_path, label):
    step = _click_step(f"click '{label}'", label)
    assert is_write_shaped(label)
    step.risk = infer_step_risk(step).risk
    workflow = Workflow(name="sample", steps=[step])
    assert step.risk == "irreversible" and is_consequential(step, workflow)
    store = ItemApprovalStore(tmp_path / "run")
    gate = ApprovalGate("each_item", approval_store=store, approval_wait_s=0)
    gate.begin_item(run_id="run-1", bundle_content_digest="a" * 64, profile="standard")
    verdict = gate.before_step(
        StepContext(
            step=step,
            workflow=workflow,
            step_index=0,
            run_id="run-1",
            result=StepResult(step_id=step.id, intent=step.intent, ok=False),
            frame=lambda: _FAKE_PNG_1,
            form_state=lambda _: ("dom", "sha256:" + "3" * 64),
        )
    )
    assert not verdict.proceed
    assert len(store.requests()) == 1


@pytest.mark.parametrize(
    "label", ["Orders", "Pending", "Sign in", "Postal code", "Wireless"]
)
def test_navigation_does_not_match_a_commit(label):
    assert not is_write_shaped(label)


@pytest.mark.parametrize(
    "alert",
    [
        "Allergy alert",
        "Wrong-patient warning",
        "Wrong patient",
        "Duplicate order",
        "Critical alert",
    ],
)
@pytest.mark.parametrize("structured", [True, False])
def test_default_guard_stops_banner_before_delivery(tmp_path, alert, structured):
    if structured:
        backend = _FakeClinicBackend(
            frames=[_FAKE_PNG_1], modal={"body": alert, "is_modal": False}
        )
        vision = _FakeVision()
    else:
        backend = _NoModalReaderBackend(frames=[_FAKE_PNG_1])
        vision = _OcrVision(lambda _: alert)
    step = _click_step("click 'Pend'", "Pend")
    report = Replayer(backend, vision=vision).run(
        Workflow(name="sample", steps=[step]),
        bundle_dir=tmp_path,
        run_dir=tmp_path / "run",
    )
    assert not report.success and report.results[0].safety_halt
    assert "Clinical modal guard halted" in report.results[0].error
    assert backend.clicks == backend.dismissed_modals == []


@pytest.mark.parametrize("synthetic", [False, True])
def test_guard_opt_out_requires_a_synthetic_fixture(synthetic):
    from openadapt_flow.runtime.clinic_hooks import run_clinical_modal_guard

    backend = _FakeClinicBackend(frames=[_FAKE_PNG_1], modal="Allergy alert")
    replayer = Replayer(
        backend,
        vision=_FakeVision(),
        clinic_hooks=ClinicHooksConfig(
            check_clinical_modals=False, synthetic_fixture=synthetic
        ),
    )
    step = _click_step("click 'Save'", "Save")
    result = StepResult(step_id=step.id, intent=step.intent, ok=False)
    _, error = run_clinical_modal_guard(replayer, step, _FAKE_PNG_1, result)
    assert (error is None) == synthetic


def test_no_gate_cannot_deliver_a_downgraded_commit(tmp_path):
    from tests.test_replayer import FakeBackend, FakeVision, Match

    (tmp_path / "t.png").write_bytes(b"template")
    step = _click_step("Open", "Pend")
    step.risk = "reversible"
    step.anchor.click_point = (110, 105)
    step.anchor.region = (100, 100, 50, 20)
    backend = FakeBackend()
    vision = FakeVision()
    vision.template_results = [Match((110, 105), (100, 100, 50, 20)) for _ in range(4)]
    report = Replayer(backend, vision=vision).run(
        Workflow(name="sample", steps=[step]),
        bundle_dir=tmp_path,
        run_dir=tmp_path / "run",
    )
    assert not report.success and not backend.actions
    assert "per-save approval" in report.results[0].error


def test_compiler_refuses_lowering_commit_risk(tmp_path):
    from openadapt_flow.compiler import compile_recording
    from tests.test_distill import A, B, _recording

    event = dict(
        kind="click",
        x=30,
        y=20,
        structural={"role": "button", "name": "Order EKG", "selector": "#action"},
    )
    rec = _recording(tmp_path, [(event, A, B)])
    with pytest.raises(ValueError, match="Cannot downgrade"):
        compile_recording(
            rec,
            tmp_path / "bundle",
            name="sample",
            risk_overrides={"step_000": "reversible"},
        )


def test_custom_rules_cannot_hide_a_warning():
    from openadapt_flow.clinical_modals import ModalPolicyPack
    from openadapt_flow.runtime.clinic_hooks import check_clinical_modal_on_frame

    observed = check_clinical_modal_on_frame(
        "Allergy warning: synthetic", policy_pack=ModalPolicyPack(())
    )
    assert observed.should_halt and not observed.can_dismiss


@pytest.mark.parametrize("extra", ["", "Wrong patient", "Allergy alert"])
def test_a_timeout_cannot_hide_a_warning_or_authorize_a_save(extra):
    from openadapt_flow.runtime.clinic_hooks import run_clinical_modal_guard

    backend = _FakeClinicBackend(
        frames=[_FAKE_PNG_1],
        modal={"body": f"Session timeout. {extra}", "buttons": ["Continue"]},
    )
    replayer = Replayer(backend, vision=_FakeVision())
    step = _click_step("Click Pend", "Pend")
    result = StepResult(step_id=step.id, intent=step.intent, ok=False)
    _, refusal = run_clinical_modal_guard(
        replayer, step, _FAKE_PNG_1, result, before_interstitial=True
    )
    assert bool(refusal) == bool(extra)
    _, refusal = run_clinical_modal_guard(replayer, step, _FAKE_PNG_1, result)
    assert refusal and result.safety_halt
    assert backend.clicks == backend.dismissed_modals == []


def test_an_allergy_field_on_a_record_header_is_not_an_alert():
    """The text of a normal screen, as benchmark/ophth_vdi_preflight draws it."""
    from openadapt_flow.clinical_modals import ModalSnapshot
    from openadapt_flow.runtime.clinic_hooks import check_clinical_modal_on_frame

    header = "Patient: Test Record | Age: 61 | Sex: F | Allergy: {} | Visit notes"
    for value in ("None", "Penicillin"):
        assert not check_clinical_modal_on_frame(header.format(value)).should_halt
    # The same words in an open dialog still stop the run.
    dialog = ModalSnapshot(title="", body="Allergy: Penicillin", buttons=("OK",))
    observed = check_clinical_modal_on_frame(dialog, allow_dismiss_benign=True)
    assert observed.should_halt and not observed.can_dismiss
