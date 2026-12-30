"""A local synthetic catalog. The parser neither listens nor launches a run."""

import json
from pathlib import Path

import pytest

from openadapt_flow import voice_intent
from openadapt_flow.approval_mode.gate import ApprovalGate
from openadapt_flow.approval_mode.item_approval import ItemApprovalStore
from openadapt_flow.ir import ActionKind, ParamSpec, Step, Workflow
from openadapt_flow.qualification import certify_project, init_project
from openadapt_flow.runtime.replayer import Replayer
from openadapt_flow.verification import VerificationTier
from openadapt_flow.voice_intent import (
    VoiceBinding,
    VoiceIntent,
    build_voice_pack,
    parse_voice_intent,
)
from tests.test_approval_mode_each_item import APPROVE, FormBackend, Person
from tests.test_qualification_project import (
    _configure,
    _environment,
    _record_passing_campaign,
    _workflow,
)
from tests.test_replayer import FakeVision, Match
from tests.test_risk import _click_step

BANNER = "b" * 64
ORDER = "Order a stat 12-lead EKG for chest pain."


@pytest.fixture
def catalog(monkeypatch):
    # Grammar tests isolate the qualification service. The full campaign
    # below exercises the actual policy and signed evidence.
    monkeypatch.setattr(
        voice_intent, "current_certification_matches", lambda w, policy: True
    )
    config = json.loads(
        (Path(__file__).parent / "fixtures/synthetic_voice_catalog.json").read_text()
    )
    packs = []
    for name, data in config.items():
        specs = {k: ParamSpec(name=k, **v) for k, v in data.pop("parameters").items()}
        step = (
            _click_step("Click Pend", "Pend")
            if any(spec.voice and spec.voice.stop_at for spec in specs.values())
            else Step(id="read", action=ActionKind.WAIT, intent="View reports")
        )
        workflow = Workflow(name=name, steps=[step], param_specs=specs)
        init_project(workflow, environment=_environment())
        packs.append(build_voice_pack(workflow, **data))
    return packs


def parse(text, catalog):
    return parse_voice_intent(text, catalog, expected_patient_banner_hash=BANNER)


@pytest.mark.parametrize(
    "utterance",
    [
        "don't order a stat EKG",
        "Don’t order a stat 12-lead EKG for chest pain",
        "cancel the EKG order",
        "do not order an EKG, just compare the last three",
        "order an EKG for the next patient, not this one",
        "file this EKG as not abnormal",
        "hold off " + ORDER,
        "never " + ORDER,
        ORDER + " without a signature",
        ORDER + " not stat",
        ORDER + " no",
        ORDER + " stop",
    ],
)
def test_negation_rejects_entire_utterance(catalog, utterance):
    result = parse(utterance, catalog)
    assert result.status == "rejected_negation"
    assert result.workflow_id is None and not result.params


@pytest.mark.parametrize(
    "utterance",
    [
        "order an EEG",
        "order an EKG",
        "order a stat EKG",
        "file this EKG as abnormal and route to cardiology",
        ORDER + " and sign",
        ORDER + " and route to cardiology",
        ORDER + " for the next patient",
        "order a stat routine 12-lead EKG for chest pain",
        "order a stat 18-lead EKG for chest pain",
        "order a stat 12-lead EKG for a different indication",
        "order a fast 12-lead EKG for chest pain",
        "compare the last 0 EKGs",
        "compare the last 11 EKGs",
        "compare the last -1 EKGs",
        "compare the last 3 EKGs from 2026-12-12 to 2026-11-30",
        "compare the last 3 EKGs from 2026-02-29 to 2026-05-10",
    ],
)
def test_unknown_or_ambiguous_words_never_select_a_workflow(catalog, utterance):
    result = parse(utterance, catalog)
    assert result.status == "needs_clarification" and result.question.endswith("?")
    assert result.workflow_id is None and not result.params


def test_read_count_range_and_glanceable_card(catalog):
    intent = parse(
        "Pull the last three EKGs for this patient and compare PR and QTc.", catalog
    )
    assert intent.status == "matched" and intent.workflow_id == "ekg_compare_prior"
    assert intent.params == {"count": 3} and intent.approval_mode == "glanceable"
    ranged = parse("Compare the last 5 EKGs from 2025-01-01 to 2026-01-01", catalog)
    assert ranged.params == {"count": 5, "date_range": "2025-01-01 to 2026-01-01"}
    assert (
        parse("Compare the last 50 EKGs", catalog).question
        == "How many results should I compare, from 1 to 10?"
    )


@pytest.mark.parametrize("lead", ["12-lead", "12 lead", "twelve lead"])
def test_pend_card_and_strict_slots(catalog, lead):
    intent = parse(ORDER.replace("12-lead", lead), catalog)
    assert intent.status == "matched" and intent.workflow_id == "ekg_pend_order"
    assert intent.approval_mode == "explicit_click" and intent.stop_at == "pend"
    assert intent.params == {
        "lead_type": "12-lead",
        "priority": "stat",
        "indication": "chest pain",
    }
    assert intent.expected_patient_banner_hash == BANNER
    encoded = intent.model_dump_json()
    assert (
        ORDER not in encoded and json.loads(encoded)["schema"] == "openadapt.intent/v1"
    )
    assert VoiceIntent.model_validate_json(encoded) == intent
    assert (
        parse("Pend a routine 12-lead EKG for palpitations", catalog).params["priority"]
        == "routine"
    )
    assert (
        parse("Order a fast 12-lead EKG for chest pain", catalog).question
        == "Which approved priority should I use?"
    )


def test_no_stale_or_duplicate_match(catalog):
    assert parse(ORDER, []).status == "needs_clarification"
    copy = catalog[1].workflow.model_copy(deep=True)
    copy.name = "another_draft"
    other = build_voice_pack(copy, aliases=catalog[1].aliases, stop_at="pend")
    assert (
        parse(ORDER, [*catalog, other]).question
        == "Which of the matching workflows should I use?"
    )
    catalog[1].workflow.name = "changed"
    assert parse(ORDER, catalog).status == "needs_clarification"
    copy.steps[0].anchor.ocr_text = "Sign"
    with pytest.raises(ValueError):
        build_voice_pack(copy, stop_at="pend")


def test_real_qualification_and_edited_version(tmp_path):
    workflow = _workflow()
    with pytest.raises(ValueError, match="qualification"):
        build_voice_pack(workflow)
    _configure(workflow, tier=VerificationTier.INDEPENDENT_SYSTEM)
    evidence = tmp_path / "evidence"
    _record_passing_campaign(workflow, evidence)
    assert certify_project(
        workflow,
        policy=voice_intent.load_policy("clinical-write"),
        evidence_root=evidence,
    ).passed
    pack = build_voice_pack(workflow)
    assert pack.current(workflow)
    assert pack.card.approval_mode == "explicit_click"
    assert set(pack.card.fields) == set(workflow.params)
    assert len(pack.aliases) >= 2
    from openadapt_flow.compiler.patch import KeepStep, WorkflowPatch, apply_patch

    patch = WorkflowPatch.for_workflow(
        workflow, (KeepStep(step_id=workflow.steps[0].id),)
    )
    draft = apply_patch(workflow, patch).workflow
    assert not pack.current(draft)
    assert all(not case.results for case in draft.qualification.cases)
    with pytest.raises(ValueError, match="qualification"):
        build_voice_pack(draft)
    workflow.steps[0].intent = "Changed"
    assert not pack.current(workflow)


@pytest.mark.parametrize("stage", [0, 1, 2])
@pytest.mark.parametrize("observed", ["c" * 64, None, ""])
def test_banner_mismatch_retires_card_at_every_stage(catalog, stage, observed):
    live = [BANNER]
    voice = VoiceBinding(
        ORDER, catalog, expected_patient_banner_hash=BANNER, read_banner=lambda: live[0]
    )
    workflow = catalog[1].workflow
    calls = [
        voice.pre_card,
        lambda: voice.pre_action(
            workflow, parse(ORDER, catalog).params, ApprovalGate("each_item")
        ),
        lambda: voice.pre_write(
            workflow, workflow.steps[0], parse(ORDER, catalog).params
        ),
    ]
    for call in calls[:stage]:
        call()
    live[0] = observed
    with pytest.raises(ValueError, match="banner"):
        calls[stage]()
    live[0] = BANNER
    with pytest.raises(ValueError, match="out-of-order"):
        calls[stage]()


@pytest.mark.parametrize("mode", [None, "not_gated", "problems_only"])
def test_voice_cannot_approve_a_write(catalog, mode):
    voice = VoiceBinding(
        ORDER, catalog, expected_patient_banner_hash=BANNER, read_banner=lambda: BANNER
    )
    intent = voice.pre_card()
    with pytest.raises(ValueError, match="explicit click"):
        voice.pre_action(
            catalog[1].workflow, intent.params, ApprovalGate(mode) if mode else None
        )


def test_synthetic_nonclinical_workflow(catalog):
    wf = Workflow(
        name="show_invoices",
        steps=[Step(id="open", action=ActionKind.WAIT, intent="View")],
        param_specs={
            "count": ParamSpec(
                name="count", type="number", voice={"minimum": 2, "maximum": 20}
            )
        },
    )
    init_project(wf, environment=_environment())
    pack = build_voice_pack(wf)
    voice = VoiceBinding(
        "run show invoices count 2",
        [pack],
        expected_patient_banner_hash=BANNER,
        read_banner=lambda: BANNER,
    )
    assert voice.pre_card().params == {"count": 2}
    with pytest.raises(ValueError, match="changed"):
        voice.pre_action(wf, {"count": True}, None)


@pytest.mark.parametrize("change", [None, "patient", "alert"])
def test_replay_rechecks_banner_after_person_answers(
    tmp_path, catalog, approver, change
):
    wf = catalog[1].workflow
    (tmp_path / "t.png").write_bytes(b"template")
    wf.steps[0].anchor.click_point = (110, 105)
    wf.steps[0].anchor.region = (100, 100, 50, 20)
    pack = build_voice_pack(wf, aliases=catalog[1].aliases, stop_at="pend")
    live = [BANNER]
    voice = VoiceBinding(
        ORDER, [pack], expected_patient_banner_hash=BANNER, read_banner=lambda: live[0]
    )
    intent = voice.pre_card()
    run = tmp_path / "run"
    person = Person([APPROVE])
    person.store = ItemApprovalStore(run)
    backend = FormBackend()
    if change == "patient":
        person.on_wait = lambda: live.__setitem__(0, "c" * 64)
    elif change == "alert":
        person.on_wait = lambda: setattr(backend, "read_modal", lambda: "Allergy alert")
    gate = ApprovalGate(
        "each_item",
        approval_store=person.store,
        approval_wait_s=5,
        sleep=person.sleep,
        monotonic=person.monotonic,
    )
    vision = FakeVision()
    vision.template_results = [Match((110, 105), (100, 100, 50, 20)) for _ in range(4)]
    report = Replayer(
        backend, vision=vision, approval_gate=gate, voice_binding=voice
    ).run(wf, params=intent.params, bundle_dir=tmp_path, run_dir=run)
    assert len(person.seen) == 1
    if change:
        assert not report.success and not backend.actions
        reason = (
            "banner mismatch" if change == "patient" else "Clinical modal guard halted"
        )
        assert reason in report.results[0].error
    else:
        assert any(a[0] == "click" for a in backend.actions), report.results[0].error


def test_voice_limits_and_stop_are_bound_to_the_qualified_schema(catalog):
    wf = Workflow(
        name="queue_batch",
        steps=[_click_step("Click Queue", "Queue")],
        param_specs={
            "units": ParamSpec(
                name="units",
                type="number",
                voice={"minimum": 12, "maximum": 32, "stop_at": "Queue"},
            )
        },
    )
    wf.steps[0].risk = "irreversible"
    init_project(wf, environment=_environment())
    pack = build_voice_pack(wf)
    for n in (12, 32):
        intent = parse(f"queue batch units {n}", [pack])
        assert intent.stop_at == "queue" and intent.params == {"units": n}
        assert intent.approval_mode == "explicit_click"
    for n in (11, 33):
        assert parse(f"queue batch units {n}", [pack]).status == "needs_clarification"
    with pytest.raises(ValueError, match="differs"):
        build_voice_pack(wf, stop_at="pend")
    wf.param_specs["units"] = ParamSpec(
        name="units",
        type="number",
        voice={"minimum": 1, "maximum": 9, "stop_at": "Archive"},
    )
    assert not pack.current(wf)
    with pytest.raises(ValueError, match="only write"):
        build_voice_pack(wf)


def test_missing_or_conflicting_voice_metadata_refuses(catalog):
    wf = catalog[1].workflow.model_copy(deep=True)
    wf.param_specs["priority"].voice = None
    with pytest.raises(ValueError, match="stop target"):
        build_voice_pack(wf)
    wf = catalog[0].workflow.model_copy(deep=True)
    wf.param_specs["count"].voice = None
    with pytest.raises(ValueError, match="range"):
        build_voice_pack(wf)
    with pytest.raises(ValueError, match="range"):
        ParamSpec(name="size", type="number", voice={"minimum": 9, "maximum": 1})
