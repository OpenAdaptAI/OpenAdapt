from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from openadapt.transducer_deliverable_probes import (
    PassiveWireReceiptParser,
    PromptDeliverableChecker,
    ReadOnlyOsStatProbes,
    check_file_exists_and_contains,
    check_file_hidden_attribute,
    check_folder_contains_and_parent_cleared,
    extract_prompt_obligations,
    extract_referenced_paths,
    parse_cdp_save_response,
    verify_text_deliverable,
)

# ---------------------------------------------------------------------------
# PromptDeliverableChecker
# ---------------------------------------------------------------------------

REPORT_PROMPT = (
    "Look up order ORD-4471 and write a summary to report.md. "
    "What was the total shipping cost? "
    "Which warehouse fulfilled the order?"
)
TOOL_OUTPUT = (
    '{"order": "ORD-4471", "shipping_cost": "1,250.00", "warehouse": "Riverside"}'
)


def kinds(obligations):
    out: dict[str, list[str]] = {}
    for o in obligations:
        out.setdefault(o.kind, []).append(o.text)
    return out


def test_extracts_files_questions_and_identifiers():
    k = kinds(extract_prompt_obligations(REPORT_PROMPT))
    assert k["output_file"] == ["report.md"]
    assert len(k["sub_question"]) == 2
    assert "ORD-4471" in k["literal"]


def test_extracts_enumerated_and_section_requirements():
    prompt = (
        "Create notes.txt with these items:\n"
        "1. Summarize the incident timeline\n"
        "2. List affected customers\n"
        "The memo must include background, impact and next steps."
    )
    k = kinds(extract_prompt_obligations(prompt))
    assert "Summarize the incident timeline" in k["requirement"]
    assert "List affected customers" in k["requirement"]
    assert {"background", "impact", "next steps"} <= set(k["requirement"])
    # List ordinals are structure, not literals to echo.
    assert "1" not in k.get("literal", [])


def test_abbreviations_are_not_output_files():
    k = kinds(
        extract_prompt_obligations("Pick a fruit, e.g. apples, and save to out.csv.")
    )
    assert k["output_file"] == ["out.csv"]


def test_grounded_full_coverage_is_verified():
    obligations = extract_prompt_obligations(REPORT_PROMPT)
    artifact = (
        "Order ORD-4471 summary.\n"
        "Total shipping cost: $1,250.00.\n"
        "The Riverside warehouse fulfilled the order."
    )
    v = verify_text_deliverable(artifact, obligations, [TOOL_OUTPUT])
    assert v.outcome == "VERIFIED", v.reasons
    assert not v.missing and not v.ungrounded_claims
    assert "1,250.00" in v.grounded_claims
    assert len(v.evidence_digest) == 64


def test_file_exists_but_missing_subquestion_is_not_verified():
    obligations = extract_prompt_obligations(REPORT_PROMPT)
    artifact = "Order ORD-4471 summary.\nTotal shipping cost: $1,250.00."
    v = verify_text_deliverable(artifact, obligations, [TOOL_OUTPUT])
    assert v.outcome == "COMPLETED_UNVERIFIED"
    assert any("warehouse" in m.lower() for m in v.missing)


def test_ungrounded_numbers_and_ids_are_flagged():
    obligations = extract_prompt_obligations(REPORT_PROMPT)
    artifact = (
        "Order ORD-4471 summary.\n"
        "Total shipping cost: $3,999.00 under invoice INV-0093.\n"
        "The Riverside warehouse fulfilled the order."
    )
    v = verify_text_deliverable(artifact, obligations, [TOOL_OUTPUT])
    assert v.outcome == "COMPLETED_UNVERIFIED"
    assert "3,999.00" in v.ungrounded_claims
    assert "INV-0093" in v.ungrounded_claims
    assert "ORD-4471" in v.grounded_claims


def test_numbers_grounded_only_by_tool_output_need_that_output():
    obligations = extract_prompt_obligations(REPORT_PROMPT)
    artifact = (
        "Order ORD-4471: shipping cost 1250 dollars; Riverside warehouse fulfilled it."
    )
    assert (
        verify_text_deliverable(artifact, obligations, [TOOL_OUTPUT]).outcome
        == "VERIFIED"
    )
    v = verify_text_deliverable(artifact, obligations)
    assert v.outcome == "COMPLETED_UNVERIFIED"
    assert "1250" in v.ungrounded_claims


def test_missing_target_identifier_is_not_verified():
    obligations = extract_prompt_obligations(REPORT_PROMPT)
    artifact = (
        "Shipping cost was 1,250.00 and the Riverside warehouse fulfilled the order."
    )
    v = verify_text_deliverable(artifact, obligations, [TOOL_OUTPUT])
    assert v.outcome == "COMPLETED_UNVERIFIED"
    assert "ORD-4471" in v.missing


@pytest.mark.parametrize("artifact", ["", "   \n", "TODO", "N/A", "lorem ipsum dolor"])
def test_empty_or_placeholder_is_refused(artifact):
    v = verify_text_deliverable(artifact, extract_prompt_obligations(REPORT_PROMPT))
    assert v.outcome == "REFUSED"
    assert "report.md" in v.missing


def test_judgment_obligation_caps_at_completed_unverified():
    prompt = "Assess whether the patient should be referred to cardiology."
    obligations = extract_prompt_obligations(prompt)
    assert any(o.judgment for o in obligations)
    artifact = "The patient should be referred to cardiology given the symptoms."
    v = verify_text_deliverable(artifact, obligations)
    assert v.outcome == "COMPLETED_UNVERIFIED"
    assert v.judgment_obligations
    assert not v.missing


def test_checker_takes_text_not_paths(tmp_path):
    # A file existing on disk earns nothing: only its content is graded.
    f = tmp_path / "report.md"
    f.write_text("")
    v = PromptDeliverableChecker.verify_text_deliverable(
        f.read_text(), extract_prompt_obligations(REPORT_PROMPT)
    )
    assert v.outcome == "REFUSED"


def test_verdict_digest_is_deterministic():
    obligations = extract_prompt_obligations(REPORT_PROMPT)
    a = verify_text_deliverable(
        "Order ORD-4471 cost 1,250.00", obligations, [TOOL_OUTPUT]
    )
    b = verify_text_deliverable(
        "Order ORD-4471 cost 1,250.00", obligations, [TOOL_OUTPUT]
    )
    c = verify_text_deliverable(
        "Order ORD-4471 cost 1,250.01", obligations, [TOOL_OUTPUT]
    )
    assert a.evidence_digest == b.evidence_digest != c.evidence_digest


# ---------------------------------------------------------------------------
# PassiveWireReceiptParser
# ---------------------------------------------------------------------------


def test_frappe_style_nested_200_confirms_with_name_id():
    body = json.dumps(
        {
            "data": {
                "name": "CUST-2025-00017",
                "doctype": "Customer",
                "customer_name": "Acme Corp",
                "territory": "North",
            }
        }
    )
    r = parse_cdp_save_response(
        "https://erp.example/api/resource/Customer",
        200,
        "POST",
        body,
        {"customer_name": "Acme Corp", "territory": "north"},
    )
    assert r.confirmed, r.reason
    assert r.record_id == "CUST-2025-00017" and r.id_key == "name"
    assert set(r.matched_fields) == {"customer_name", "territory"}
    assert len(r.evidence_digest) == 64


def test_rpc_message_envelope_on_put():
    body = json.dumps({"message": {"name": "a1b2c3d4e5", "status": "Open", "qty": 3.0}})
    r = parse_cdp_save_response(
        "https://x.example/api/method/save", 200, "put", body, {"qty": "3"}
    )
    assert r.confirmed and r.record_id == "a1b2c3d4e5"


def test_rest_result_envelope_prefers_sys_id_and_camel_case_keys():
    body = json.dumps(
        {
            "result": {
                "sys_id": "9d3f00aa",
                "number": "INC0010023",
                "shortDescription": "Printer down",
            }
        }
    )
    r = parse_cdp_save_response(
        "https://x.example/api/table/incident",
        201,
        "POST",
        body,
        {"short_description": "Printer down"},
    )
    assert r.confirmed
    assert r.record_id == "9d3f00aa" and r.id_key == "sys_id"


def test_json_api_data_id_with_attributes():
    body = json.dumps(
        {
            "data": {
                "type": "articles",
                "id": "42",
                "attributes": {"title": "Hello", "tags": ["a", "b"]},
            }
        }
    )
    r = parse_cdp_save_response(
        "https://x.example/articles", 201, "POST", body, {"title": "Hello"}
    )
    assert r.confirmed
    assert r.record_id == "42" and r.id_key == "id"
    assert r.matched_fields["title"] == "data.attributes.title"


def test_top_level_list_response_uses_first_record():
    body = json.dumps([{"id": 7, "label": "x"}, {"id": 8, "label": "y"}])
    r = parse_cdp_save_response("https://x.example/items", 200, "PATCH", body)
    assert r.confirmed and r.record_id == "7"


def test_human_name_is_not_taken_as_record_id():
    body = json.dumps({"data": {"name": "Jane Smith", "email": "jane@example.com"}})
    r = parse_cdp_save_response("https://x.example/people", 200, "POST", body)
    assert not r.confirmed and r.record_id is None
    r2 = parse_cdp_save_response(
        "https://x.example/people", 200, "POST", body, {"email": "jane@example.com"}
    )
    assert r2.confirmed and r2.record_id is None


def test_value_match_under_renamed_key():
    body = json.dumps(
        {"data": {"id": 1, "fields": {"customer": {"display": "Acme Corp"}}}}
    )
    r = parse_cdp_save_response(
        "https://x.example/o", 200, "POST", body, {"customer_name": "Acme Corp"}
    )
    assert r.confirmed


@pytest.mark.parametrize(
    "status,method,body,reason",
    [
        (500, "POST", '{"id": 1}', "not 2xx"),
        (200, "GET", '{"id": 1}', "not a state-mutating"),
        (200, "POST", "<html>ok</html>", "not JSON"),
        (204, "POST", "", "not JSON"),
        (200, "POST", '{"errors": [{"detail": "bad"}]}', "errors"),
        (200, "POST", '{"exc": "Traceback ..."}', "exc"),
        (200, "POST", '{"success": false, "data": {"id": 3}}', "success"),
        (200, "POST", '{"status": "error", "id": 3}', "status"),
        (200, "POST", '"saved"', "no JSON object"),
        (200, "POST", '{"ok": true}', "no server-assigned id"),
    ],
)
def test_wire_fails_closed(status, method, body, reason):
    r = parse_cdp_save_response("https://x.example/save", status, method, body)
    assert not r.confirmed
    assert reason in r.reason


def test_wire_mismatched_and_missing_fields_fail_closed():
    body = json.dumps({"data": {"id": "R-1", "status": "Draft"}})
    r = PassiveWireReceiptParser.parse_cdp_save_response(
        "https://x.example/r", 200, "POST", body, {"status": "Submitted"}
    )
    assert not r.confirmed and r.mismatched_fields == {"status": ("Submitted", "Draft")}
    r2 = parse_cdp_save_response(
        "https://x.example/r", 200, "POST", body, {"amount": "10"}
    )
    assert not r2.confirmed and r2.missing_fields == ("amount",)


# ---------------------------------------------------------------------------
# ReadOnlyOsStatProbes
# ---------------------------------------------------------------------------


def test_extract_referenced_paths():
    text = 'Move the PDFs from ~/Documents into "~/Documents/Old Archive" and check /tmp/out.txt.'
    paths = extract_referenced_paths(text)
    assert "~/Documents" in paths
    assert "~/Documents/Old Archive" in paths
    assert "/tmp/out.txt" in paths


def test_file_exists_and_contains(tmp_path):
    f = tmp_path / "notes.txt"
    f.write_text("alpha beta gamma")
    ok = check_file_exists_and_contains(f, ["alpha", "gamma"])
    assert ok.verified and len(ok.evidence_digest) == 64
    bad = check_file_exists_and_contains(f, ["alpha", "delta"])
    assert not bad.verified and "1 expected substring" in bad.detail
    assert check_file_exists_and_contains(f).verified
    missing = check_file_exists_and_contains(tmp_path / "nope.txt")
    assert not missing.verified
    assert not check_file_exists_and_contains(tmp_path).verified


def test_probes_are_read_only(tmp_path):
    f = tmp_path / "notes.txt"
    f.write_text("alpha")
    before = os.stat(f)
    check_file_exists_and_contains(f, ["alpha"])
    check_file_hidden_attribute(f)
    after = os.stat(f)
    assert (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)


def make_docs(tmp_path):
    docs = tmp_path / "Documents"
    archive = docs / "Archive"
    archive.mkdir(parents=True)
    return docs, archive


def test_documents_to_archive_move_verified(tmp_path):
    docs, archive = make_docs(tmp_path)
    for name in ("a.pdf", "b.PDF"):
        (archive / name).write_text("x")
    (docs / "keep.txt").write_text("stay")
    r = check_folder_contains_and_parent_cleared(archive, docs, extension="pdf")
    assert r.verified, r.detail
    r2 = check_folder_contains_and_parent_cleared(
        archive, docs, expected_names=["a.pdf"]
    )
    assert r2.verified


def test_documents_to_archive_copy_not_move_fails(tmp_path):
    docs, archive = make_docs(tmp_path)
    (archive / "a.pdf").write_text("x")
    (docs / "a.pdf").write_text("x")
    r = check_folder_contains_and_parent_cleared(archive, docs, extension=".pdf")
    assert not r.verified and "still in" in r.detail


def test_documents_to_archive_leftover_extension_fails(tmp_path):
    docs, archive = make_docs(tmp_path)
    (archive / "a.pdf").write_text("x")
    (docs / "c.pdf").write_text("x")
    r = ReadOnlyOsStatProbes.check_folder_contains_and_parent_cleared(
        archive, docs, "pdf"
    )
    assert not r.verified


def test_documents_to_archive_expected_name_absent_fails(tmp_path):
    docs, archive = make_docs(tmp_path)
    (archive / "a.pdf").write_text("x")
    r = check_folder_contains_and_parent_cleared(
        archive, docs, expected_names=["a.pdf", "b.pdf"]
    )
    assert not r.verified and "missing from" in r.detail


def test_folder_probe_empty_target_and_missing_dirs(tmp_path):
    docs, archive = make_docs(tmp_path)
    assert not check_folder_contains_and_parent_cleared(
        archive, docs, extension="pdf"
    ).verified
    assert not check_folder_contains_and_parent_cleared(
        tmp_path / "nope", docs
    ).verified
    assert not check_folder_contains_and_parent_cleared(
        archive, tmp_path / "nope"
    ).verified


def test_hidden_dotfile(tmp_path):
    hidden = tmp_path / ".secret"
    hidden.write_text("x")
    visible = tmp_path / "plain.txt"
    visible.write_text("x")
    assert check_file_hidden_attribute(hidden).verified
    r = check_file_hidden_attribute(visible)
    assert not r.verified and "not hidden" in r.detail
    assert not check_file_hidden_attribute(tmp_path / "absent").verified


@pytest.mark.skipif(
    sys.platform != "darwin" or not hasattr(os, "chflags"),
    reason="macOS UF_HIDDEN only",
)
def test_hidden_uf_hidden_flag(tmp_path):
    f = tmp_path / "flagged.txt"
    f.write_text("x")
    os.chflags(f, os.stat(f).st_flags | stat.UF_HIDDEN)
    r = check_file_hidden_attribute(f)
    assert r.verified and "UF_HIDDEN" in r.detail


@pytest.mark.parametrize(
    "prompt,artifact",
    [
        (
            "The report should list each warehouse and its best-selling item. "
            "Which warehouse shipped order ORD-4471?",
            "Riverside warehouse shipped order ORD-4471; its best-selling item "
            "is the lamp. Each warehouse is listed.",
        ),
        (
            "Copy the clinical note for MRN-889123 into note.txt.",
            "Clinical note for MRN-889123: patient stable.",
        ),
        ("Pass the arguments from args.json.", "--verbose --dry-run"),
    ],
)
def test_words_near_judgment_do_not_cap_outcome(prompt, artifact):
    obligations = extract_prompt_obligations(prompt)
    assert not any(o.judgment for o in obligations)
    v = verify_text_deliverable(artifact, obligations)
    assert v.outcome == "VERIFIED", v.reasons


def test_prose_including_is_not_a_section_list():
    prompt = "Look up all orders including cancelled ones and write to out.csv."
    assert "requirement" not in kinds(extract_prompt_obligations(prompt))


def test_short_legit_deliverable_is_not_refused():
    v = verify_text_deliverable(
        "hello", extract_prompt_obligations("Write hello to out.txt")
    )
    assert v.outcome == "VERIFIED", v.reasons


def test_json_api_strong_id_beats_inner_number():
    body = json.dumps(
        {"data": {"id": "42", "attributes": {"number": "555-1234", "title": "T"}}}
    )
    r = parse_cdp_save_response("https://x.example/a", 201, "POST", body)
    assert r.confirmed and r.record_id == "42" and r.id_key == "id"
