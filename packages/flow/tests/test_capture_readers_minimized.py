"""Readers of a network capture see what a minimized capture kept, or refuse.

Since captures keep only declared fields (#2480), a save is written as
``body_minimized``/``form_minimized`` with no ``body``/``form``, and a
response as ``response_minimized``. Each reader here either rebuilds what it
needs from the kept fields or refuses, saying a field was withheld or the
body is unreadable; none reads a body it can't see as an empty one (#2789).

Every capture is made by the real minimizer (``minimize_line``), the way the
recorder writes it. For each reader: a kept field is used, a withheld field
is refused, an opaque (cut) body is refused, and a raw capture still works.
Synthetic values only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from openadapt_flow.capture_bodies import (
    ALL,
    BodyUnreadable,
    FieldsWithheld,
    request_body,
    request_hidden,
    response_hidden,
)
from openadapt_flow.capture_privacy import BodyMinimizer, minimize_line

NOTE = "Synthetic note: cough, 3 days"


def _minimized(line: dict[str, Any], keep: list[str]) -> dict[str, Any]:
    """``line`` as the default (minimized) capture writes it."""
    return minimize_line(line, BodyMinimizer(keep_fields=keep))


def _save_line(**extra: Any) -> dict[str, Any]:
    line: dict[str, Any] = {
        "t": 2.1,
        "method": "POST",
        "url": "http://127.0.0.1:1/api/encounter",
        "request_type": "application/json",
        "body": json.dumps({"patient_id": "p1", "type": "Triage", "note": NOTE}),
        "status": 200,
        "response_type": "application/json",
        "response_text": json.dumps({"ok": True, "id": 7}),
    }
    line.update(extra)
    return line


# -- the shared helper ---------------------------------------------------------


def test_helper_rebuilds_kept_json_and_names_what_was_withheld() -> None:
    line = _minimized(_save_line(), ["patient_id", "type"])
    seen = request_body(line)
    assert seen.kind == "json" and seen.minimized
    assert json.loads(seen.text or "") == {"patient_id": "p1", "type": "Triage"}
    assert seen.withheld == ("note",)
    with pytest.raises(FieldsWithheld, match="note") as exc:
        request_body(line, need=ALL, what="save")
    assert exc.value.fields == ("note",)
    assert "--capture-network-bodies raw" in exc.value.why
    # Named fields are full paths, compared case-exact.
    assert request_body(line, need=["type"]).kept == ("patient_id", "type")
    with pytest.raises(FieldsWithheld, match="Type"):
        request_body(line, need=["Type"])


def test_helper_rebuilds_a_minimized_form_as_pairs() -> None:
    line = _save_line(request_type="application/x-www-form-urlencoded")
    del line["body"]
    line["form"] = [["patient_id", "p1"], ["note", NOTE], ["csrf_token", "s" * 12]]
    seen = request_body(_minimized(line, ["patient_id", "note"]))
    assert seen.kind == "form" and seen.form == [["patient_id", "p1"], ["note", NOTE]]
    # A session token is withheld like any field, and kept apart.
    assert seen.withheld == () and seen.secrets == ("csrf_token",)
    with pytest.raises(FieldsWithheld, match="csrf_token"):
        request_body(_minimized(line, ["patient_id", "note"]), need=["csrf_token"])


def test_helper_refuses_an_opaque_body_and_passes_a_raw_one() -> None:
    cut = _minimized(_save_line(request_truncated=True), ["patient_id"])
    assert cut["body_minimized"]["format"] == "opaque"
    with pytest.raises(BodyUnreadable, match="did not keep the save's body"):
        request_body(cut, what="save")
    assert request_hidden(cut)
    raw = _save_line()
    assert request_body(raw, need=ALL).text == raw["body"]
    assert not request_hidden(raw) and not response_hidden(raw)


def test_a_binary_body_a_raw_capture_also_cannot_read_is_not_hidden() -> None:
    # A raw capture writes an opaque descriptor for a binary upload too.
    line = {
        "method": "POST",
        "url": "http://x/upload",
        "request_type": "application/octet-stream",
        "body_minimized": BodyMinimizer().opaque(
            b"\x00\x01", "application/octet-stream"
        ),
    }
    assert not request_hidden(line)
    with pytest.raises(BodyUnreadable):
        request_body(line)


def test_a_minimized_html_response_is_hidden() -> None:
    page = _minimized(
        {
            "method": "GET",
            "url": "http://x/chart",
            "status": 200,
            "response_type": "text/html",
            "response_text": "<p>Saved</p>",
        },
        [],
    )
    assert page["response_minimized"]["format"] == "opaque"
    assert response_hidden(page)


# -- undo_proposal --------------------------------------------------------------


def _undo_step():
    from openadapt_flow.ir import ActionKind, Step
    from openadapt_flow.runtime.effects import Effect, EffectKind

    return Step(
        id="save_triage",
        intent="save triage encounter",
        action=ActionKind.KEY,
        key="Enter",
        risk="irreversible",
        effects=[
            Effect(
                kind=EffectKind.RECORD_WRITTEN,
                match={"patient_id": "p1", "type": "Triage"},
                expected_count=1,
                count_new_only=True,
                risk="irreversible",
                timeout_s=1.0,
            )
        ],
    )


def _undo(lines: list[dict[str, Any]]):
    from openadapt_flow.undo_proposal import network_candidates

    step = _undo_step()
    return network_candidates(step, step.effects[0], lines, {})


def test_undo_uses_the_kept_selector_fields_and_the_kept_id() -> None:
    line = _minimized(_save_line(), ["patient_id", "type", "id"])
    assert "body" not in line and "response_text" not in line
    [candidate], note = _undo([line])
    assert note == ""
    assert candidate.undo.steps[0].api_binding.method == "DELETE"
    assert "returned a record id" in candidate.basis


def test_undo_refuses_when_a_selector_field_was_withheld() -> None:
    line = _minimized(_save_line(), ["patient_id", "id"])
    candidates, note = _undo([line])
    assert candidates == []
    assert "withheld the POST request's type" in note
    assert "--capture-network-bodies raw" in note


def test_undo_refuses_when_a_later_write_was_withheld() -> None:
    # The kept save is found, but a later write the capture withheld might
    # be the save instead: refuse rather than pick the earlier one.
    later = _save_line(t=3.0, url="http://127.0.0.1:1/api/encounter/2")
    lines = [
        _minimized(_save_line(), ["patient_id", "type", "id"]),
        _minimized(later, ["note"]),
    ]
    candidates, note = _undo(lines)
    assert candidates == [] and "withheld" in note


def test_undo_says_the_response_id_was_withheld() -> None:
    line = _minimized(_save_line(), ["patient_id", "type"])
    candidates, note = _undo([line])
    assert candidates == []
    assert "withheld the save's response" in note and "--identifier" in note


def test_undo_refuses_an_opaque_save_body() -> None:
    line = _minimized(_save_line(request_truncated=True), ["patient_id", "type"])
    candidates, note = _undo([line])
    assert candidates == []
    assert "did not keep the POST request's body" in note


def test_undo_from_a_raw_capture_is_unchanged() -> None:
    [candidate], note = _undo([_save_line()])
    assert note == "" and candidate.undo.steps[0].api_binding.method == "DELETE"


# -- record_check_proof.body_template ------------------------------------------


PROOF_PARAMS = {"patient_id": "p1", "note": NOTE}
DEFAULT_BODY = {"default": "body"}


def _template(lines: list[dict[str, Any]]) -> dict[str, str]:
    from openadapt_flow.record_check_proof import body_template

    return body_template(lines, PROOF_PARAMS, DEFAULT_BODY)


def test_proof_template_from_a_fully_kept_save_matches_the_raw_one() -> None:
    expected = {"patient_id": "{patient_id}", "type": "Triage", "note": "{note}"}
    assert _template([_save_line()]) == expected
    kept = _minimized(_save_line(), ["patient_id", "type", "note"])
    assert _template([kept]) == expected


def test_proof_template_refuses_a_withheld_field_instead_of_the_default() -> None:
    from openadapt_flow.record_check_proof import ProofUnavailable

    line = _minimized(_save_line(), ["patient_id", "note"])
    with pytest.raises(
        ProofUnavailable, match="withheld the POST /api/encounter's type"
    ):
        _template([line])
    # A session token the save sent is withheld too: the proof can't send it.
    with_token = _save_line(
        body=json.dumps({"patient_id": "p1", "note": NOTE, "csrf_token": "t" * 12})
    )
    with pytest.raises(ProofUnavailable, match="csrf_token"):
        _template([_minimized(with_token, ["patient_id", "note"])])


def test_proof_template_refuses_an_opaque_body() -> None:
    from openadapt_flow.record_check_proof import ProofUnavailable

    line = _minimized(_save_line(request_truncated=True), ["patient_id"])
    with pytest.raises(ProofUnavailable, match="did not keep"):
        _template([line])


def test_proof_template_of_a_form_save_uses_the_default_as_before() -> None:
    form = _save_line(request_type="application/x-www-form-urlencoded")
    del form["body"]
    form["form"] = [["patient_id", "p1"], ["note", NOTE]]
    assert _template([form]) == DEFAULT_BODY
    assert _template([_minimized(form, ["patient_id"])]) == DEFAULT_BODY


# -- record_check_synthesis ------------------------------------------------------


def test_write_values_read_the_kept_fields_and_say_what_is_withheld() -> None:
    from openadapt_flow.record_check_synthesis import _write_unseen, _write_values

    raw = _save_line()
    assert _write_values(raw) == {"patient_id": "p1", "type": "Triage", "note": NOTE}
    assert _write_unseen(raw) is None
    kept = _minimized(raw, ["patient_id", "type", "note"])
    assert _write_values(kept) == _write_values(raw)
    assert _write_unseen(kept) is None
    part = _minimized(raw, ["patient_id", "note"])
    assert _write_values(part) == {"patient_id": "p1", "note": NOTE}
    assert "withheld the POST request's type" in (_write_unseen(part) or "")
    cut = _minimized(_save_line(request_truncated=True), ["patient_id"])
    assert _write_values(cut) == {}
    assert "did not keep the POST request's body" in (_write_unseen(cut) or "")


@pytest.fixture
def e2e_service(tmp_path):
    from benchmark.effect_e2e.record_service import serve

    handle = serve(tmp_path / "record.db")
    yield handle
    handle.stop()


def _rewrite(rec: Path, change, *, bodies: str = "minimized") -> Path:
    """Apply ``change`` to each capture line; the header says ``bodies`` as
    the recorder's does."""
    path = rec / "network.jsonl"
    header, *lines = [json.loads(x) for x in path.read_text().splitlines()]
    header["bodies"] = bodies
    path.write_text(
        "".join(json.dumps(x) + "\n" for x in [header, *map(change, lines)])
    )
    return rec


def _minimize_writes(keep: list[str], **extra: Any):
    """Minimize each write's request the real way, leaving the responses
    raw, so the reads are found and the write's body is what is tested."""

    def change(line: dict[str, Any]) -> dict[str, Any]:
        if line["method"] == "GET":
            return line
        out = _minimized({**line, **extra}, keep)
        out["response_text"] = line["response_text"]
        out.pop("response_minimized", None)
        return out

    return change


def test_synthesis_matches_on_a_kept_sent_constant(tmp_path, e2e_service) -> None:
    from openadapt_flow.record_check_synthesis import synthesize
    from tests._record_check_fixtures import effect_e2e_recording

    rec = effect_e2e_recording(tmp_path / "rec", e2e_service.base_url)
    raw = synthesize(rec)
    assert raw.effects[0].match["type"].literal == "Triage"
    _rewrite(rec, _minimize_writes(["patient_id", "type", "note"]))
    kept = synthesize(rec)
    # The kept constant tells the saved record apart, as in the raw capture.
    assert kept.effects[0].match["type"].literal == "Triage"
    assert not any("can't match on every sent value" in n for n in kept.search.notes)


def test_synthesis_says_a_withheld_sent_value_is_not_matched(
    tmp_path, e2e_service
) -> None:
    from openadapt_flow.record_check_synthesis import synthesize
    from tests._record_check_fixtures import effect_e2e_recording

    rec = effect_e2e_recording(tmp_path / "rec", e2e_service.base_url)
    _rewrite(rec, _minimize_writes(["patient_id", "note"]))
    proposal = synthesize(rec)
    assert "type" not in proposal.effects[0].match
    assert any(
        "can't match on every sent value" in n and "type" in n
        for n in proposal.search.notes
    )


def test_synthesis_lists_an_opaque_write_as_uncovered_with_its_reason(
    tmp_path, e2e_service
) -> None:
    from openadapt_flow.record_check_synthesis import synthesize
    from tests._record_check_fixtures import effect_e2e_recording

    rec = effect_e2e_recording(tmp_path / "rec", e2e_service.base_url)
    _rewrite(rec, _minimize_writes(["patient_id"], request_truncated=True))
    proposal = synthesize(rec)
    assert any(
        "did not keep the POST request's body" in u for u in proposal.search.uncovered
    )
    assert not any("no read returns" in u for u in proposal.search.uncovered)


def test_synthesis_from_a_fully_minimized_capture_says_it_needs_raw(
    tmp_path, e2e_service
) -> None:
    from openadapt_flow.record_check_synthesis import synthesize
    from tests._record_check_fixtures import effect_e2e_recording

    rec = effect_e2e_recording(tmp_path / "rec", e2e_service.base_url)
    _rewrite(rec, lambda line: _minimized(line, ["patient_id", "type", "note"]))
    proposal = synthesize(rec)
    # The reads' records are withheld: no record check is built from them.
    assert not any(s.is_target for s in proposal.search.surfaces)
    assert any("--capture-network-bodies raw" in n for n in proposal.search.notes)


# -- compiler/api_proposal ------------------------------------------------------


def _json_recording(tmp_path: Path, change, *, bodies: str = "minimized") -> Path:
    from tests.test_api_step_json import BODY, _recording

    return _rewrite(_recording(tmp_path, BODY), change, bodies=bodies)


@pytest.mark.parametrize(
    "keep",
    [
        # Even every field kept: the API step would send a body rebuilt
        # without its key order or empty values, so it is not proposed.
        ["firstName", "lastName", "age", "assignedUserId", "teams"],
        ["firstName", "lastName", "age"],
    ],
)
def test_api_step_is_not_proposed_from_a_minimized_json_save(tmp_path, keep) -> None:
    from openadapt_flow.compiler.api_proposal import propose_api_step
    from tests.test_api_step_json import _workflow

    rec = _json_recording(tmp_path, lambda line: _minimized(line, keep))
    wf, step, reasons = propose_api_step(_workflow(), rec)
    assert step is None
    assert "kept only the declared fields of the save's request" in reasons[0]
    assert "--capture-network-bodies raw" in reasons[0]


def test_api_step_is_not_proposed_from_an_opaque_save(tmp_path) -> None:
    from openadapt_flow.compiler.api_proposal import propose_api_step
    from tests.test_api_step_json import _workflow

    rec = _json_recording(
        tmp_path,
        lambda line: _minimized({**line, "request_truncated": True}, ["firstName"]),
    )
    _wf, step, reasons = propose_api_step(_workflow(), rec)
    assert step is None and "--capture-network-bodies raw" in reasons[0]


def test_api_step_is_not_proposed_from_a_minimized_form_save(tmp_path) -> None:
    from openadapt_flow.compiler.api_proposal import propose_api_step
    from tests.test_api_tier_web_form import _recording, _workflow

    rec = _rewrite(
        _recording(tmp_path),
        lambda line: _minimized(line, ["form_lname", "form_state", "form_note"]),
    )
    _wf, step, reasons = propose_api_step(_workflow(), rec)
    assert step is None
    assert "POST /app/save.php" in reasons[0] and "form page" in reasons[0]


def test_api_step_from_a_raw_json_save_is_still_proposed(tmp_path) -> None:
    from openadapt_flow.compiler.api_proposal import propose_api_step
    from tests.test_api_step_json import _workflow

    rec = _json_recording(tmp_path, lambda line: line, bodies="raw")
    _wf, step, reasons = propose_api_step(_workflow(), rec)
    assert step is not None, reasons


# -- tx/network_bridge ---------------------------------------------------------


def test_network_bridge_refuses_a_minimized_body_and_converts_a_raw_one() -> None:
    from openadapt_flow.tx.network_bridge import network_capture_entries_to_har

    har = network_capture_entries_to_har([_save_line()])
    [entry] = har["log"]["entries"]
    assert json.loads(entry["request"]["postData"]["text"])["type"] == "Triage"
    for keep in (["patient_id", "type", "note", "ok", "id"], ["patient_id"]):
        with pytest.raises(ValueError, match="--capture-network-bodies raw"):
            network_capture_entries_to_har([_minimized(_save_line(), keep)])
    cut = _minimized(_save_line(request_truncated=True), ["patient_id"])
    with pytest.raises(ValueError, match="request body"):
        network_capture_entries_to_har([cut])


# -- raw captures also write opaque bodies: those are not "hidden" -------------


def _raw_opaque_shapes() -> list[dict[str, Any]]:
    """Lines a raw capture writes with an opaque descriptor, as
    ``network_capture`` does: a multipart body with a file, a binary body
    and response over the size cap, and a response type it keeps as bytes."""
    m = BodyMinimizer()
    base = {"t": 3.0, "method": "POST", "url": "http://127.0.0.1:1/upload"}
    return [
        {
            **base,
            "request_type": "multipart/form-data",
            "body_omitted": "multipart",
            "body_minimized": m.opaque(b"--b\r\nfile", "multipart/form-data"),
            "status": 200,
        },
        {
            **base,
            "request_type": "application/octet-stream",
            "request_truncated": True,
            "body_minimized": m.opaque(
                b"\x00" * 8, "application/octet-stream", truncated=True
            ),
            "status": 200,
            "response_type": "application/pdf",
            "response_truncated": True,
            "response_minimized": m.opaque(b"%PDF", "application/pdf", truncated=True),
        },
        {
            **base,
            "method": "GET",
            "url": "http://127.0.0.1:1/feed.xml",
            "status": 200,
            "response_type": "text/xml",
            "response_minimized": m.opaque(b"<a/>", "text/xml"),
        },
    ]


@pytest.mark.parametrize("shape", range(3))
def test_raw_capture_opaque_shapes_are_not_hidden(shape: int) -> None:
    from openadapt_flow.record_check_synthesis import _write_unseen
    from openadapt_flow.tx.network_bridge import network_capture_entries_to_har

    line = _raw_opaque_shapes()[shape]
    assert not request_hidden(line) and not response_hidden(line)
    assert _write_unseen(line) is None
    network_capture_entries_to_har([line])  # does not raise, as on main


@pytest.mark.parametrize("shape", range(3))
def test_raw_capture_opaque_shapes_leave_undo_and_proof_as_on_main(shape) -> None:
    other = _raw_opaque_shapes()[shape]
    [candidate], note = _undo([_save_line(), other])
    assert note == "" and candidate.undo.steps[0].api_binding.method == "DELETE"
    assert _template([other, _save_line()]) == {
        "patient_id": "{patient_id}",
        "type": "Triage",
        "note": "{note}",
    }


@pytest.mark.parametrize("shape", range(2))
def test_raw_capture_opaque_write_is_not_called_minimized_by_api_step(
    tmp_path, shape
) -> None:
    from openadapt_flow.compiler.api_proposal import propose_api_step
    from tests.test_api_step_json import BODY, _recording, _workflow

    rec = _recording(tmp_path, BODY)
    path = rec / "network.jsonl"
    extra = {**_raw_opaque_shapes()[shape], "t": 7.3}
    path.write_text(path.read_text() + json.dumps(extra) + "\n")
    _wf, step, reasons = propose_api_step(_workflow(), rec)
    # As on main: the extra write refuses the JSON step, for that reason.
    assert step is None and "also sent POST /upload" in reasons[0]


def test_undo_refuses_a_later_write_whose_withheld_values_may_match() -> None:
    # A form names its fields its own way: the match falls back to values,
    # and a later form whose value fields were withheld might be the save.
    later = {
        "t": 3.0,
        "method": "POST",
        "url": "http://127.0.0.1:1/encounter.php",
        "request_type": "application/x-www-form-urlencoded",
        "form": [["form_pid", "p1"], ["form_type", "Triage"]],
        "status": 200,
    }
    lines = [
        _minimized(_save_line(), ["patient_id", "type", "id"]),
        _minimized(later, ["form_pid"]),
    ]
    candidates, note = _undo(lines)
    assert candidates == [] and "form_type" in note and "record values" in note


def test_read_cover_refuses_a_write_it_kept_nothing_of() -> None:
    from types import SimpleNamespace

    from openadapt_flow import record_check_synthesis as rcs
    from openadapt_flow.read_discovery import cover

    cut = _minimized(_save_line(request_truncated=True), ["patient_id"])
    search = rcs.ReadSearch(write_requests=[cut], read_discovery={})
    # Only the promoted read's config is read before the refusal.
    promoted: Any = SimpleNamespace(
        config={"records_path": "/api/encounter", "base_url": "http://127.0.0.1:1"}
    )

    def no_probe(url: str) -> Any:
        raise AssertionError(f"probed {url}")

    assert (
        cover({"patient_id": "p1"}, search, promoted, captured=[], get=no_probe) is None
    )
    assert search.read_discovery is not None
    assert "did not keep" in search.read_discovery["covering_read"]["reason"]


# -- read discovery: a withheld sent value is not "not sent" ---------------------


def _partly_kept_search() -> Any:
    from openadapt_flow import record_check_synthesis as rcs

    # The save sent patient_id and type; the capture kept only patient_id.
    line = _minimized(_save_line(), ["patient_id"])
    return rcs.ReadSearch(write_requests=[line], read_discovery={})


def _no_probe(url: str) -> Any:
    raise AssertionError(f"probed {url}")


def test_read_cover_refuses_a_write_whose_sent_fields_were_withheld() -> None:
    from types import SimpleNamespace

    from openadapt_flow.read_discovery import cover

    search = _partly_kept_search()
    promoted: Any = SimpleNamespace(
        config={"records_path": "/api/encounter", "base_url": "http://127.0.0.1:1"}
    )
    params = {"patient_id": "p1", "type": "Triage"}
    assert cover(params, search, promoted, captured=[], get=_no_probe) is None
    assert search.read_discovery is not None
    reason = search.read_discovery["covering_read"]["reason"]
    assert "withheld the POST request's" in reason and "type" in reason


def test_read_discover_refuses_a_write_whose_sent_fields_were_withheld() -> None:
    from openadapt_flow.read_discovery import discover

    search = _partly_kept_search()
    params = {"patient_id": "p1", "type": "Triage"}
    assert discover(params, search, get=_no_probe) is None
    assert search.read_discovery is not None
    assert search.read_discovery["status"] == "unavailable"
    assert "type" in search.read_discovery["reason"]
    assert search.read_discovery["probes"] == []
