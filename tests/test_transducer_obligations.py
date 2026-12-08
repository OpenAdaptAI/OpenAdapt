from __future__ import annotations

import pytest

from openadapt.transducer_obligations import (
    MicroHandoffResolution,
    ObligationStatus,
    apply_human_resolution,
    build_micro_handoff,
    compile_obligations_from_spec,
    diff_readback_against_obligations,
    evaluate_readback_with_completeness,
    is_multi_record_list_view,
    mark_drafted_from_action,
    merge_obligations_from_document,
)

PROMPT = (
    "Submit prior auth REF-2024-0017 for MRN-889123, CPT 99213 and J1745, "
    "diagnosis E11.9 on 2025-03-04 (also 03/05/2025), cost $1,250.00, "
    'note must say "failed conservative therapy".'
)


def by_kind(obs):
    d = {}
    for o in obs:
        d.setdefault(o.kind, []).append(o.expected_value)
    return d


def test_extraction():
    k = by_kind(compile_obligations_from_spec(PROMPT))
    assert sorted(k["identifier"]) == ["MRN-889123", "REF-2024-0017"]
    assert k["cpt"] == ["99213"]
    assert k["hcpcs"] == ["J1745"]
    assert k["icd10"] == ["E11.9"]
    assert sorted(k["date"]) == ["03/05/2025", "2025-03-04"]
    assert k["amount"] == ["$1,250.00"]
    assert k["phrase"] == ["failed conservative therapy"]


def test_ids_not_double_counted_as_icd():
    k = by_kind(compile_obligations_from_spec("Use PA-A12 now"))
    assert "icd10" not in k


def test_structured_fields():
    obs = compile_obligations_from_spec(
        "",
        {"patient": "Jane Roe", "claim": "CLM-77", "n": 3, "skip": None, "x": {"a": 1}},
    )
    ids = {o.field_id: o for o in obs}
    assert set(ids) == {"field:patient", "field:claim", "field:n"}
    assert ids["field:claim"].exact_match and not ids["field:patient"].exact_match


def test_drafted_tracking():
    obs = compile_obligations_from_spec(PROMPT)
    ids = mark_drafted_from_action(obs, "type E11.9 into diagnosis")
    assert ids == ["icd10:E11.9"]
    assert next(o for o in obs if o.kind == "cpt").status is ObligationStatus.PENDING
    assert mark_drafted_from_action(obs, "E11.9") == []


@pytest.mark.parametrize("kw", [{"is_toast": True}, {"is_editable": True}])
def test_rejects_toast_and_editable(kw):
    obs = compile_obligations_from_spec(PROMPT)
    r = diff_readback_against_obligations(obs, PROMPT, **kw)
    assert not r.all_verified and r.coverage_ratio == 0.0
    assert len(r.missing_obligations) == len(obs)


def test_partial_coverage_refused_and_prompt_lists_only_missing():
    obs = compile_obligations_from_spec(PROMPT)
    mark_drafted_from_action(obs, "99213")
    r = diff_readback_against_obligations(
        obs, "Reference: REF-2024-0017\nPatient MRN: MRN-889123\nSeen for e11.9"
    )
    assert not r.all_verified and r.coverage_ratio < 1.0
    miss = {o.expected_value for o in r.missing_obligations}
    assert "E11.9" in miss  # in the text, but not the value of any field
    assert "REF-2024-0017" not in miss and "REF-2024-0017" not in r.reason
    assert "HOLD_DONE" in r.reason and "99213" in r.reason
    cpt = next(o for o in obs if o.kind == "cpt")
    assert cpt.status is ObligationStatus.PENDING_EFFECT
    assert next(o for o in obs if o.kind == "hcpcs").status is ObligationStatus.MISSING


def test_full_coverage_verifies_with_normalised_free_text():
    obs = compile_obligations_from_spec(PROMPT)
    text = (
        "Reference: REF-2024-0017\nMRN: MRN-889123\nCPT: 99213 | HCPCS: J1745\n"
        "Diagnosis: e11.9\nService date: 2025-03-04\nEncounter date: 03/05/2025\n"
        "Cost: $1,250.00\nNote: Failed Conservative Therapy"
    )
    r = diff_readback_against_obligations(obs, text)
    assert r.all_verified and r.coverage_ratio == 1.0 and not r.missing_obligations
    assert all(o.status is ObligationStatus.VERIFIED for o in obs)


def test_values_only_found_in_page_text_are_not_verified():
    # The same values as above, run together with no labels: each one is
    # present, none is shown to be a field's value.
    obs = compile_obligations_from_spec(PROMPT)
    text = (
        "REF-2024-0017 MRN-889123 99213 J1745 E11.9 2025-03-04 03/05/2025 "
        "$1,250.00 Failed   Conservative Therapy"
    )
    r = diff_readback_against_obligations(obs, text)
    assert not r.all_verified and r.coverage_ratio == 0.0


@pytest.mark.parametrize(
    "spec, fields, readback",
    [
        ("Charge $250.", None, "Charge: $1,250.00"),
        ("Visit on 2026-11-29.", None, "Visit: 2026-11"),
        ("", {"patient": "John Smith"}, "Patient: John Smith-Jones"),
        (
            "Open MRN-104.",
            None,
            "Worklist: MRN-104 Jane Doe | Open chart: MRN-207 Bob Roe",
        ),
        ("", {"dose": "5"}, "Dose: 50 mg"),
        ("", {"mrn": "1234"}, "MRN: 12345"),
        ("", {"dose": "5"}, "Dose: 5 mg\nDose: 10 mg"),
        # A label that says the value isn't this record's saved value.
        ("File CLM-1234.", None, "Error: CLM-1234"),
        ("Charge $250.00.", None, "Not saved: $250.00"),
        (
            'Note "failed conservative therapy".',
            None,
            "Required phrase missing: failed conservative therapy",
        ),
        ("File CLM-1234.", None, "Previous claim: CLM-1234"),
        ("Open MRN-104.", None, "Worklist: MRN-104 Jane Doe"),
        ("Code E11.9.", None, "Diagnosis: E11.9 I10"),
        ("Open MRN-104.", None, "Chart\nMRN: MRN-104 (Jane Doe)"),
    ],
)
def test_loose_matches_never_verify(spec, fields, readback):
    obs = compile_obligations_from_spec(spec, fields)
    assert obs
    r = diff_readback_against_obligations(obs, readback)
    assert not r.all_verified
    assert all(o.status is not ObligationStatus.VERIFIED for o in obs)


@pytest.mark.parametrize(
    "spec, fields, readback",
    [
        ("Charge $250.", None, "Charge: $250.00"),
        ("Visit on 2026-11-29.", None, "Visit: Nov 29, 2026"),
        ("", {"patient": "John Smith"}, "Patient: John Smith\nDOB: 1990-01-01"),
        ("Open MRN-104.", None, "Chart\nMRN: MRN-104"),
        ("Open MRN-104.", None, "Medical Record Number: MRN-104"),
        ("File CLM-1234.", None, "Claim No.: CLM-1234"),
        ("Charge $250.00.", None, "Total charge: $250.00"),
        ("", {"dose": "5"}, "Dose: 5 mg"),
        ("", {"patient_name": "Jane Roe"}, "Patient name: Jane Roe"),
    ],
)
def test_bound_values_verify(spec, fields, readback):
    obs = compile_obligations_from_spec(spec, fields)
    r = diff_readback_against_obligations(obs, readback)
    assert r.all_verified, r.reason


@pytest.mark.parametrize(
    "readback, verified",
    [
        # A worklist: two claim IDs, so the page doesn't show which was saved.
        ("Claim ID: CLM-1234 | Claim ID: CLM-5678", False),
        ("Open: CLM-1234\nNext: CLM-5678", False),
        # The same ID in two fields is still two fields carrying the prefix.
        ("Claim ID: CLM-1234\nParent claim: CLM-1234", False),
        # One field holds the ID.
        ("Claim ID: CLM-1234", True),
        ("Claim ID: CLM-1234\nStatus: Filed", True),
    ],
)
def test_prefix_labelled_id_needs_the_one_field_with_its_prefix(readback, verified):
    obs = compile_obligations_from_spec("File claim CLM-1234.")
    assert [o.label for o in obs] == ["CLM"]
    assert diff_readback_against_obligations(obs, readback).all_verified is verified


@pytest.mark.parametrize(
    "readback",
    [
        # Sentences and toasts report that a save was claimed, not the record.
        "Saved CLM-3 and REF-20.",
        "CLM-1234 saved, total $1,250.00",
    ],
)
def test_sentence_readbacks_do_not_verify(readback):
    obs = compile_obligations_from_spec("File CLM-1234 and CLM-3, REF-20, $1,250.00.")
    r = diff_readback_against_obligations(obs, readback)
    assert not r.all_verified


def test_empty_obligations_vacuous():
    assert diff_readback_against_obligations([], "x").all_verified


def test_handoff_round_trip():
    obs = compile_obligations_from_spec("code J1745")
    t = build_micro_handoff(
        run_id="r1",
        task_id="t1",
        reason="stalled",
        blocker_kind="stalled_selector",
        current_url="https://x/y",
        missing_obligations=obs,
        stalled_selectors=["#old", "#keep"],
    )
    assert t.missing_obligations == ["HCPCS code: J1745"]
    assert "J1745" in t.suggested_human_action
    patch = apply_human_resolution(
        t, MicroHandoffResolution(t.ticket_id, True, {"click": "#new"}, "#keep")
    )
    assert patch["applied"] and patch["selector_hints"][0]["selector"] == "#keep"
    assert patch["avoid_selectors"] == ["#old"]
    assert not apply_human_resolution(t, MicroHandoffResolution(t.ticket_id, False))[
        "applied"
    ]
    with pytest.raises(ValueError):
        apply_human_resolution(t, MicroHandoffResolution("other", True))


DOC = (
    "Fax FAX-1001 re denial DEN-022 for referral REF-2025-004, "
    "HCPCS E0601, AUTH-77, NPI: 1234567890."
)


def test_merge_extracts_new_ids():
    obs = merge_obligations_from_document([], DOC, source_label="fax")
    vals = {o.expected_value for o in obs}
    assert {
        "REF-2025-004",
        "DEN-022",
        "E0601",
        "FAX-1001",
        "AUTH-77",
        "1234567890",
    } <= vals


def test_merge_dedups_and_preserves_status():
    existing = compile_obligations_from_spec("REF-2025-004")
    existing[0].status = ObligationStatus.DRAFTED
    merged = merge_obligations_from_document(existing, DOC)
    refs = [o for o in merged if o.expected_value.lower() == "ref-2025-004"]
    assert len(refs) == 1 and refs[0].status is ObligationStatus.DRAFTED
    again = merge_obligations_from_document(merged, DOC)
    assert len(again) == len(merged)


@pytest.mark.parametrize(
    "text, multi_record",
    [
        ("CLM-1 CLM-2 CLM-3 CLM-4", True),
        ("DOC-A DOC-B DOC-C DOC-D", True),
        ("JOB-4-A job-4-b JOB-4-C job-4-d", True),
        ("CLM-1 CLM-2 CLM-3 clm-1 CLM-1 REF-4", False),
        ("CLM-1 CLM-2 REF-1 REF-2 DOC-1 DOC-2", False),
        ("follow-up follow-through follow-on follow-back", False),
        ("", False),
    ],
)
def test_worklist_cardinality_is_per_prefix_and_distinct(text, multi_record):
    assert is_multi_record_list_view(text) is multi_record


def test_worklist_filters_all_values_to_existing_obligations_or_task_anchors():
    worklist = "\n".join(f"CLM-{i} | $10.00 | 2025-01-01" for i in range(1, 41))
    existing = compile_obligations_from_spec("CLM-7")
    existing[0].status = ObligationStatus.DRAFTED

    merged = merge_obligations_from_document(
        existing,
        worklist,
        structured_fields={"unrelated": "REF-42", "selected_claim": "CLM-7"},
        task_instruction="Open clm-17 for 2025-01-01. Exclude sample CLM-3-extra.",
    )

    assert by_kind(merged) == {
        "identifier": ["CLM-7", "CLM-17"],
        "date": ["2025-01-01"],
        "field": ["CLM-7"],
    }
    assert merged[0] is existing[0] and merged[0].status is ObligationStatus.DRAFTED
    assert merge_obligations_from_document(existing, worklist) == existing
    assert merge_obligations_from_document([], worklist) == []


def test_worklist_accepts_an_anchored_id_from_an_unfamiliar_prefix():
    merged = merge_obligations_from_document(
        [], "DOC-A DOC-B DOC-C DOC-D", task_instruction="Review DOC-C."
    )
    assert by_kind(merged) == {"identifier": ["DOC-C"]}
    assert merged[0].label == "DOC (document)"


def test_completeness_combines_deterministic_and_narrative():
    obs = compile_obligations_from_spec("REF-1-1 and DEN-9")
    res = evaluate_readback_with_completeness(
        obs,
        "saved REF-1-1",
        intake_context="intake",
        completeness_auditor=lambda c, r: {
            "complete": False,
            "missing": ["failed conservative therapy"],
            "reason": "x",
        },
    )
    assert not res.all_verified
    kinds = {o.kind for o in res.missing_obligations}
    assert kinds == {"identifier", "narrative_criterion"}
    assert "failed conservative therapy" in res.reason and "DEN-9" in res.reason


def test_completeness_pass_and_exception_and_toast():
    obs = compile_obligations_from_spec("REF-1-1")
    ok = evaluate_readback_with_completeness(
        obs,
        "REF-1-1",
        intake_context="i",
        completeness_auditor=lambda c, r: {"complete": True, "missing": []},
    )
    assert ok.all_verified

    def boom(c, r):
        raise RuntimeError("down")

    bad = evaluate_readback_with_completeness(
        obs, "REF-1-1", intake_context="i", completeness_auditor=boom
    )
    assert not bad.all_verified
    called = []
    toast = evaluate_readback_with_completeness(
        obs,
        "REF-1-1",
        intake_context="i",
        is_toast=True,
        completeness_auditor=lambda c, r: called.append(1) or {"complete": True},
    )
    assert not toast.all_verified and not called


@pytest.mark.parametrize(
    "spec, readback",
    [
        # Failure context before the label, on the same line.
        ("File CLM-1234.", "Error: Claim ID: CLM-1234 already exists"),
        ("File CLM-1234.", "Error - Claim ID: CLM-1234"),
        # Failure words after the value.
        ("File CLM-1234.", "Claim ID: CLM-1234 not found"),
        ("File CLM-1234.", "Claim ID: CLM-1234 rejected by payer"),
        ("Charge $250.00.", "Charge: $250.00 failed"),
        ("Charge $250.00.", "Copay: $250.00 not posted"),
        # Page labels that don't name the obligation.
        ("Charge $250.00.", "Unable to post: $250.00"),
        ("File CLM-1234.", "Warning: CLM-1234"),
        ("File CLM-1234.", "Filter: CLM-1234"),
        ("File CLM-1234.", "Find: CLM-1234"),
        ("File CLM-1234.", "Expected: CLM-1234"),
        ("File CLM-1234.", "Task: CLM-1234"),
        ("File CLM-1234.", "Prev claim: CLM-1234"),
        ("File CLM-1234.", "Earlier claim: CLM-1234"),
        ("File CLM-1234.", "Superseded by: CLM-1234"),
        ("Code E11.9.", "Excluded: E11.9"),
        ("File CLM-1234.", "Locked: CLM-1234"),
        ("File CLM-1234.", "Undo: CLM-1234"),
        ("Visit on 2026-11-29.", "Due: 2026-11-29"),
        ("Visit on 2026-11-29.", "Today: 2026-11-29"),
        ("Charge $250.00.", "Balance due: $250.00"),
        ("Charge $250.00.", "Requested: $250.00"),
        ("Charge $250.00.", "Copay: $250.00"),
        # Context inside the bound value.
        ("Charge $250.00.", "Charge: $250.00 (pending)"),
        ("File CLM-1234.", "Claim ID: CLM-1234 (void)"),
        ("Code E11.9.", "Diagnosis: E11.9 ruled out"),
        ("Visit on 2026-11-29.", "Visit date: 2026-11-29 (if confirmed)"),
        # Labels that share an ID prefix's letters or initials but name
        # another record.
        ("Open chart MRN-104.", "Maternal MRN: MRN-104"),
        ("Open chart MRN-104.", "Mother Record Number: MRN-104"),
        ("File claim CLM-1234.", "Claimant ID: CLM-1234"),
        ("Open chart MRN-104.", "Merged MRN: MRN-104"),
        # A modifier after an earlier field on the same line.
        ("Open chart MRN-1.", "Name: Jane Doe Previous MRN: MRN-1"),
        ("File claim CLM-1.", "Patient: Jane Doe Old Claim ID: CLM-1"),
        ("File claim CLM-1.", "Status: superseded Claim ID: CLM-1"),
        ("Open chart MRN-1.", "Previous | MRN: MRN-1"),
        ("Open chart MRN-1.", "Previous:  MRN: MRN-1"),
    ],
)
def test_page_labels_must_name_the_obligation_and_carry_no_failure(spec, readback):
    obs = compile_obligations_from_spec(spec)
    assert obs
    r = diff_readback_against_obligations(obs, readback)
    assert not r.all_verified
    assert all(o.status is not ObligationStatus.VERIFIED for o in obs)


_PHRASE = "Ships quarterly to three regional warehouses."


@pytest.mark.parametrize(
    "readback",
    [
        f"Customer Name: Acme\nCustomer Details: {_PHRASE}\nTerritory: All",
        f"Clinical Notes: {_PHRASE}",
        f"Appeal Reason: {_PHRASE}",
    ],
)
def test_phrase_verifies_as_whole_value_of_compound_free_text_label(readback):
    obs = compile_obligations_from_spec(f'Set the details field to: "{_PHRASE}" Save.')
    assert [o.kind for o in obs] == ["phrase"]
    assert diff_readback_against_obligations(obs, readback).all_verified


@pytest.mark.parametrize(
    "readback",
    [
        # A modifier that points at another record or an unsaved state.
        f"Previous Notes: {_PHRASE}",
        f"Draft Comment: {_PHRASE}",
        f"Expected Summary: {_PHRASE}",
        # A head noun that isn't a free-text word.
        f"Customer Name: {_PHRASE}",
        # Extra context inside the bound value, or a failure on the line.
        f"Customer Details: {_PHRASE} (not saved)",
        f"Customer Details: {_PHRASE} Error",
        f"Error: Customer Details: {_PHRASE}",
        # Only part of the phrase.
        "Customer Details: Ships quarterly",
        # One label, two different values.
        f"Customer Details: {_PHRASE}\nCustomer Details: Something else",
    ],
)
def test_phrase_compound_label_still_rejects_loose_reads(readback):
    obs = compile_obligations_from_spec(f'Set the details field to: "{_PHRASE}" Save.')
    assert not diff_readback_against_obligations(obs, readback).all_verified


def test_compound_label_rule_never_loosens_numbers():
    # The adversarial case behind the strict matcher: 5 never matches "50 mg".
    dose = compile_obligations_from_spec("", {"dose": "5"})
    assert not diff_readback_against_obligations(dose, "Dose: 50 mg").all_verified
    phrase = compile_obligations_from_spec('Record "5" in the notes.')
    assert not diff_readback_against_obligations(
        phrase, "Clinical Notes: 50 mg"
    ).all_verified
    amount = compile_obligations_from_spec("Charge $250.00.")
    assert not diff_readback_against_obligations(
        amount, "Charge Details: $1,250.00"
    ).all_verified
