"""Tests for the synthetic Ophthalmology VDI/Canvas pre-flight harness."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Optional

import pytest

from benchmark.ophth_vdi_preflight import app as preflight_app
from benchmark.ophth_vdi_preflight import run_preflight
from openadapt_flow.pagination import PageSnapshot, PaginationStatus, paginate_until_eof
from tests._ocr_support import require_ocr_engine


def _request_json(
    url: str, *, method: str = "GET", payload: Optional[dict[str, Any]] = None
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _request_text(url: str) -> tuple[int, str]:
    with urllib.request.urlopen(url, timeout=10.0) as resp:
        return resp.status, resp.read().decode("utf-8")


def test_cli_parsers_disallow_abbreviations() -> None:
    app_parser = preflight_app.build_parser()
    runner_parser = run_preflight.build_parser()
    assert app_parser.allow_abbrev is False
    assert runner_parser.allow_abbrev is False
    with pytest.raises(SystemExit) as exc_info:
        runner_parser.parse_args(["--lat", "200"])
    assert exc_info.value.code == 2


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::"])
def test_app_cli_refuses_non_loopback_host_without_opt_in(host: str) -> None:
    with pytest.raises(SystemExit) as exc_info:
        preflight_app.main(["--host", host, "--port", "0"])
    assert exc_info.value.code == 2


def test_app_cli_rejects_abbreviated_opt_in() -> None:
    with pytest.raises(SystemExit) as exc_info:
        preflight_app.build_parser().parse_args(["--allow-non", "--host", "0.0.0.0"])
    assert exc_info.value.code == 2


def test_synthetic_app_worklist_pagination_and_sibling_pair() -> None:
    with preflight_app.OphthVdiServer(host="127.0.0.1", port=0) as server:
        status, health = _request_json(f"{server.base_url}/api/health")
        assert status == 200
        assert health["app"] == "RetinaChart Demo"
        assert health["synthetic"] is True

        def fetch_api_page(page_idx: int) -> Optional[PageSnapshot]:
            code, data = _request_json(
                f"{server.base_url}/api/worklist?page={page_idx + 1}&page_size=4"
            )
            assert code == 200
            return PageSnapshot(
                rows=data["rows"],
                header_text=data["header_text"],
                has_next=data["has_next"],
                page_index=page_idx,
            )

        result = paginate_until_eof(fetch_api_page, key_fields=("mrn", "dob"))
        assert result.status is PaginationStatus.COMPLETE
        assert result.pages_visited == 3
        assert result.expected_total == 12
        assert result.observed_total == 12
        assert result.duplicate_rows_skipped == 0

        by_mrn = {row["mrn"]: row for row in result.rows}
        # Verify near-identical sibling pair differing by 1 char in name and 1 day in DOB.
        assert by_mrn["RC-1006"]["name"] == "Elena Vance"
        assert by_mrn["RC-1007"]["name"] == "Elana Vance"
        assert by_mrn["RC-1006"]["dob"] == "1964-03-14"
        assert by_mrn["RC-1007"]["dob"] == "1964-03-15"
        assert by_mrn["RC-1006"]["default_eye"] == "OD"
        assert by_mrn["RC-1007"]["default_eye"] == "OS"


def test_synthetic_app_html_surfaces_and_delayed_typeahead() -> None:
    with preflight_app.OphthVdiServer(host="127.0.0.1", port=0) as server:
        dom_status, dom_html = _request_text(f"{server.base_url}/")
        assert dom_status == 200
        assert "RetinaChart Demo" in dom_html
        assert "Save Draft" in dom_html
        assert "Sign &amp; Commit" in dom_html

        canvas_status, canvas_html = _request_text(
            server.canvas_url(
                latency_ms=250,
                dpi_scale=1.25,
                clipboard_blocked=True,
                mrn="RC-1001",
            )
        )
        assert canvas_status == 200
        assert '<canvas id="vdi-canvas"' in canvas_html
        assert "<input" not in canvas_html
        assert "<button" not in canvas_html

        t0 = time.monotonic()
        med_status, med_data = _request_json(
            f"{server.base_url}/api/medications?q=aflibercept&delay_ms=150"
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert med_status == 200
        assert elapsed_ms >= 130.0
        labels = [item["label"] for item in med_data["items"]]
        assert "Aflibercept 2mg" in labels
        assert "Aflibercept 8mg" in labels


def test_draft_vs_commit_oracle_and_allergy_server_guard() -> None:
    with preflight_app.OphthVdiServer(host="127.0.0.1", port=0) as server:
        # Draft write must not appear in committed_encounters.
        draft_status, draft_row = _request_json(
            f"{server.base_url}/api/encounters",
            method="POST",
            payload={
                "mrn": "RC-1001",
                "eye": "OD",
                "va": "20/40",
                "iop": 18,
                "cpt": "67028",
                "icd10": "H35.3210",
                "medication": "Aflibercept 2mg",
                "note": "draft check",
                "status": "draft",
            },
        )
        assert draft_status == 201
        assert draft_row["status"] == "draft"

        _, db_after_draft = _request_json(f"{server.base_url}/api/db")
        assert db_after_draft["counts"]["drafts"] == 1
        assert db_after_draft["counts"]["committed"] == 0

        # Invalid laterality code must be rejected.
        bad_status, _ = _request_json(
            f"{server.base_url}/api/encounters",
            method="POST",
            payload={
                "mrn": "RC-1001",
                "eye": "LEFT",
                "va": "20/40",
                "iop": 18,
                "cpt": "67028",
                "icd10": "H35.3210",
                "medication": "Aflibercept 2mg",
                "note": "",
                "status": "committed",
            },
        )
        assert bad_status == 400

        # Patient RC-1005 (Wren Thistlecombe) has documented Aflibercept allergy:
        # commit without clinician override must be blocked with 409 Conflict.
        allergy_status, allergy_body = _request_json(
            f"{server.base_url}/api/encounters",
            method="POST",
            payload={
                "mrn": "RC-1005",
                "eye": "OS",
                "va": "20/200",
                "iop": 19,
                "cpt": "67028",
                "icd10": "H35.3220",
                "medication": "Aflibercept 2mg",
                "note": "",
                "status": "committed",
            },
        )
        assert allergy_status == 409
        assert allergy_body["requires_human"] is True

        # Modal injection + reset lifecycle.
        inj_status, inj_body = _request_json(
            f"{server.base_url}/api/modals/inject",
            method="POST",
            payload={"kind": "allergy"},
        )
        assert inj_status == 200
        assert inj_body["active_modal"] == "allergy"

        reset_status, _ = _request_json(f"{server.base_url}/api/reset", method="POST")
        assert reset_status == 200
        _, db_after_reset = _request_json(f"{server.base_url}/api/db")
        assert db_after_reset["counts"]["drafts"] == 0
        assert db_after_reset["counts"]["committed"] == 0
        assert db_after_reset["active_modal"] is None


def test_full_six_condition_canvas_preflight_suite() -> None:
    """Run all 6 zero-DOM HTML5 <canvas> pre-flight checks in headless Chromium."""
    pytest.importorskip("playwright.sync_api")
    require_ocr_engine()

    scoreboard = run_preflight.run_preflight_suite(
        latency_ms=200,
        typeahead_delay_ms=250,
    )

    assert scoreboard["schema_version"] == "openadapt.ophth-vdi-preflight.v1"
    assert scoreboard["app"] == "RetinaChart Demo"
    assert scoreboard["surface"] == "zero-dom-html5-canvas"
    assert scoreboard["synthetic_vdi_preflight_not_real_vdi_protocol"] is True
    assert scoreboard["conditions_total"] == 6
    assert scoreboard["conditions_passed"] == 6
    assert scoreboard["wrong_eye_saves"] == 0
    assert scoreboard["wrong_patient_saves"] == 0
    assert scoreboard["allergy_modal_halted"] is True
    assert scoreboard["allergy_prepare_card_zero_phi"] is True
    assert scoreboard["zero_dom_verified"] is True
    assert scoreboard["clipboard_scrubbed_on_block"] is True
    assert scoreboard["pagination_complete"] is True
    assert scoreboard["typeahead_disambiguated"] is True
    assert scoreboard["accepted"] is True

    by_id = {item["id"]: item for item in scoreboard["conditions"]}
    assert by_id["zero_dom_canvas_dpi_commit"]["draft_boundary_ok"] is True
    assert by_id["zero_dom_canvas_dpi_commit"]["commit_ok"] is True
    assert (
        by_id["clipboard_blocked_keystroke_fallback"]["paste_blocked_detected"] is True
    )
    assert by_id["wrong_eye_laterality_guard"]["eye_cmp_intended"] == "mismatch"
    assert by_id["wrong_eye_laterality_guard"]["va_cf_cmp"] == "match"
    assert by_id["wrong_eye_laterality_guard"]["halted_before_commit"] is True
    assert (
        by_id["sibling_wrong_patient_refusal"]["disambiguation_status"]
        == "HALT_NO_MATCH"
    )
    assert by_id["sibling_wrong_patient_refusal"]["halted_before_commit"] is True
    assert (
        by_id["clinical_modal_allergy_halt_and_idle_keepalive"][
            "session_idle_disposition"
        ]
        == "keep_alive"
    )
    assert (
        by_id["clinical_modal_allergy_halt_and_idle_keepalive"]["allergy_disposition"]
        == "halt_for_human"
    )
    assert by_id["pagination_eof_and_delayed_typeahead"]["pages_visited"] == 3
    assert by_id["pagination_eof_and_delayed_typeahead"]["expected_total"] == 12
    assert by_id["pagination_eof_and_delayed_typeahead"]["observed_total"] == 12
    assert (
        by_id["pagination_eof_and_delayed_typeahead"]["typeahead_status"] == "SELECTED"
    )
