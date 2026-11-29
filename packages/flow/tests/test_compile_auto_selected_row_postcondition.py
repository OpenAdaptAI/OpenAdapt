"""Regression tests for auto-selected row detail headers during compilation.

When a search or filter step auto-selects row 1 (updating a detail header such
as ``Patient: Neil Sorenson (1984-03-12)``) and the immediately following step
explicitly clicks that row, the compiler must keep the search step's check on
the search result rather than the auto-selected header, and verify the selected
header on the explicit row-selection step instead.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import cv2
import numpy as np

import openadapt_flow.vision as vision
from openadapt_flow import sealed_set
from openadapt_flow.compiler import compile_recording
from openadapt_flow.ir import PostconditionKind
from openadapt_flow.runtime.identity_template import verify_template_identity
from openadapt_flow.runtime.replayer import Replayer
from openadapt_flow.vision.ocr import OcrLine

FIXTURE = Path(__file__).parent / "fixtures" / "selection_echo_patient_notes.json"


def _ocr(rows: list[dict]) -> list[OcrLine]:
    return [
        OcrLine(text=r["text"], region=tuple(r["region"]), confidence=r["confidence"])
        for r in rows
    ]


def _line(text: str, x: int, y: int, w: int = 200, h: int = 20) -> OcrLine:
    return OcrLine(text=text, region=(x, y, w, h), confidence=0.99)


def _render_frame(lines: list[OcrLine], *, marker_color: int = 245) -> bytes:
    image = np.full((800, 1280, 3), marker_color, dtype=np.uint8)
    for line in lines:
        x, y, _, height = line.region
        cv2.putText(
            image,
            line.text,
            (x, max(16, y + height - 2)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (15, 15, 15),
            1,
            cv2.LINE_AA,
        )
    ok, encoded = cv2.imencode(".png", image)
    assert ok
    return encoded.tobytes()


def _install_controlled_ocr(
    monkeypatch, compiler_mod, frame_map: dict[bytes, list[OcrLine]]
):
    real_ocr = compiler_mod.ocr

    def controlled_ocr(png: bytes, region=None):
        lines = frame_map.get(png)
        if lines is None:
            return real_ocr(png, region=region)
        if region is None:
            return list(lines)
        rx, ry, rw, rh = region
        return [
            line
            for line in lines
            if rx < line.region[0] + line.region[2]
            and line.region[0] < rx + rw
            and ry < line.region[1] + line.region[3]
            and line.region[1] < ry + rh
        ]

    monkeypatch.setattr(compiler_mod, "ocr", controlled_ocr)


def _text_checks(step) -> list[str]:
    return [
        pc.text
        for pc in step.expect
        if pc.kind is PostconditionKind.TEXT_PRESENT and pc.text is not None
    ]


def test_search_then_row_click_defers_auto_selected_header_and_handles_decoy(
    tmp_path: Path, monkeypatch
) -> None:
    compiler_mod = importlib.import_module("openadapt_flow.compiler.compile")
    fixture = json.loads(FIXTURE.read_text())
    search_before_lines = _ocr(fixture["search_step"]["before"])
    search_after_lines = _ocr(fixture["search_step"]["after"])
    save_before_lines = _ocr(fixture["save_step"]["before"])
    save_after_lines = _ocr(fixture["save_step"]["after"])

    # Render distinct frames so each step's pixel bytes map cleanly to its OCR.
    f_search_before = _render_frame(search_before_lines, marker_color=244)
    f_search_after = _render_frame(search_after_lines, marker_color=245)
    f_save_before = _render_frame(save_before_lines, marker_color=246)
    f_save_after = _render_frame(save_after_lines, marker_color=247)

    frame_map = {
        f_search_before: search_before_lines,
        f_search_after: search_after_lines,
        f_save_before: save_before_lines,
        f_save_after: save_after_lines,
    }
    _install_controlled_ocr(monkeypatch, compiler_mod, frame_map)

    recording = tmp_path / "recording"
    (recording / "frames").mkdir(parents=True)
    # step_000: click Search
    # step_001: click Neil Sorenson row (115, 145); screen unchanged because auto-selected
    # step_002: click Save Note (560, 490)
    frame_pairs = [
        (f_search_before, f_search_after),
        (f_search_after, f_search_after),
        (f_save_before, f_save_after),
    ]
    for idx, (before_png, after_png) in enumerate(frame_pairs):
        (recording / "frames" / f"{idx:04d}_before.png").write_bytes(before_png)
        (recording / "frames" / f"{idx:04d}_after.png").write_bytes(after_png)

    events = [
        {"i": 0, "kind": "click", "x": 560, "y": 56, "t": 1.0},
        {"i": 1, "kind": "click", "x": 115, "y": 145, "t": 2.0},
        {"i": 2, "kind": "click", "x": 560, "y": 490, "t": 3.0},
    ]
    (recording / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n"
    )
    (recording / "meta.json").write_text(
        json.dumps(
            {
                "id": "pn-decoy-regression",
                "created_at": "2026-11-03T12:00:00+00:00",
                "viewport": [1280, 800],
                "params": {"note": "recorded demonstration note"},
            }
        )
    )

    bundle = tmp_path / "bundle"
    workflow = compile_recording(recording, bundle, name="pn-decoy")
    search_step, row_step, save_step = workflow.steps

    # 1. Search step must NOT bake the auto-selected patient header; it checks
    #    the search result table instead.
    search_texts = _text_checks(search_step)
    assert "Patient: Neil Sorenson (1984-03-12)" not in search_texts
    assert search_texts == ["Sorenson"]

    # 2. Explicit row-click step verifies the selected patient header.
    row_texts = _text_checks(row_step)
    assert row_texts == ["Patient: Neil Sorenson (1984-03-12)"]

    # 3. Save step keeps its confirmation check intact.
    assert _text_checks(save_step) == ["Saved note for patient 1"]

    # 4. Evaluate compiled text_present checks against decoy vs wrong-patient screens.
    evaluator = Replayer.__new__(Replayer)
    evaluator.backend = object()
    evaluator.vision = vision
    evaluator.governed_authorization = None
    evaluator._pc_page_scale = None

    decoy_after_search = _render_frame(
        [
            _line("Neil", 23, 138, w=40),
            _line("Anderson", 219, 138, w=90),
            _line("1978-06-04", 414, 136, w=90),
            _line("Neil", 23, 178, w=40),
            _line("Sorenson", 219, 178, w=90),
            _line("1984-03-12", 414, 176, w=90),
            _line("Patient: Neil Anderson (1978-06-04)", 230, 319, w=300),
        ]
    )

    search_text_pc = next(
        pc for pc in search_step.expect if pc.kind is PostconditionKind.TEXT_PRESENT
    )
    row_text_pc = next(
        pc for pc in row_step.expect if pc.kind is PostconditionKind.TEXT_PRESENT
    )

    # Decoy above target: Search passes cleanly.
    assert evaluator._postcondition_passes(
        search_text_pc, decoy_after_search, bundle, {}
    )
    # After clicking target row: Row-click passes on Neil Sorenson.
    assert evaluator._postcondition_passes(row_text_pc, f_search_after, bundle, {})
    # Wrong patient on row click: Row-click postcondition halts!
    assert not evaluator._postcondition_passes(
        row_text_pc, decoy_after_search, bundle, {}
    )
    # Near-identical sibling row: pre-click identity template check remains intact!
    assert row_step.identity_armed is True
    assert row_step.anchor is not None and row_step.anchor.identity_template is not None
    assert (
        verify_template_identity(
            row_step.anchor.identity_template, "Sorenson 1984-03-12"
        ).status
        == "verified"
    )
    assert (
        verify_template_identity(
            row_step.anchor.identity_template, "Sorensen 1986-07-09"
        ).status
        == "mismatch"
    )


def test_live_search_type_then_row_click_defers_auto_selected_header(
    tmp_path: Path, monkeypatch
) -> None:
    compiler_mod = importlib.import_module("openadapt_flow.compiler.compile")
    before_type = [
        _line("Search", 538, 46, w=60),
        _line("James", 24, 138, w=60),
        _line("Alvarez", 215, 138, w=80),
        _line("1981-05-21", 410, 138, w=95),
        _line("Patient: James Alvarez (1981-05-21)", 230, 319, w=280),
    ]
    after_type = [
        _line("Neil", 20, 46, w=45),
        _line("Search", 538, 46, w=60),
        _line("Neil", 24, 138, w=60),
        _line("Sorenson", 215, 138, w=80),
        _line("1984-03-12", 410, 138, w=95),
        _line("Patient: Neil Sorenson (1984-03-12)", 230, 319, w=280),
    ]
    f_before = _render_frame(before_type, marker_color=244)
    f_after = _render_frame(after_type, marker_color=245)
    _install_controlled_ocr(
        monkeypatch, compiler_mod, {f_before: before_type, f_after: after_type}
    )

    recording = tmp_path / "recording"
    (recording / "frames").mkdir(parents=True)
    for idx, (b, a) in enumerate([(f_before, f_after), (f_after, f_after)]):
        (recording / "frames" / f"{idx:04d}_before.png").write_bytes(b)
        (recording / "frames" / f"{idx:04d}_after.png").write_bytes(a)

    events = [
        {"i": 0, "kind": "type", "text": "Neil", "t": 1.0},
        {"i": 1, "kind": "click", "x": 115, "y": 145, "t": 2.0},
    ]
    (recording / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n"
    )
    (recording / "meta.json").write_text(
        json.dumps(
            {
                "id": "live-search-regression",
                "created_at": "2026-11-03T12:00:00+00:00",
                "viewport": [1280, 800],
                "params": {},
            }
        )
    )

    workflow = compile_recording(recording, tmp_path / "bundle", name="live-search")
    type_step, row_step = workflow.steps
    assert "Patient: Neil Sorenson (1984-03-12)" not in _text_checks(type_step)
    assert _text_checks(row_step) == ["Patient: Neil Sorenson (1984-03-12)"]


def test_parameterized_search_and_row_click_never_leaks_auto_selected_header(
    tmp_path: Path, monkeypatch
) -> None:
    compiler_mod = importlib.import_module("openadapt_flow.compiler.compile")
    before_search = [
        _line("Search", 538, 46, w=60),
        _line("James", 24, 138, w=60),
        _line("Alvarez", 215, 138, w=80),
        _line("1981-05-21", 410, 138, w=95),
        _line("Patient: James Alvarez (1981-05-21)", 230, 319, w=280),
    ]
    after_search = [
        _line("Neil", 20, 46, w=45),
        _line("Search", 538, 46, w=60),
        _line("Neil", 24, 138, w=60),
        _line("Sorenson", 215, 138, w=80),
        _line("1984-03-12", 410, 138, w=95),
        _line("Patient: Neil Sorenson (1984-03-12)", 230, 319, w=280),
    ]
    f_before = _render_frame(before_search, marker_color=244)
    f_after = _render_frame(after_search, marker_color=245)
    _install_controlled_ocr(
        monkeypatch, compiler_mod, {f_before: before_search, f_after: after_search}
    )

    recording = tmp_path / "recording"
    (recording / "frames").mkdir(parents=True)
    for idx, (b, a) in enumerate(
        [(f_before, f_before), (f_before, f_after), (f_after, f_after)]
    ):
        (recording / "frames" / f"{idx:04d}_before.png").write_bytes(b)
        (recording / "frames" / f"{idx:04d}_after.png").write_bytes(a)

    events = [
        {"i": 0, "kind": "type", "text": "Neil", "param": "patient_first", "t": 1.0},
        {"i": 1, "kind": "click", "x": 560, "y": 56, "t": 2.0},
        {"i": 2, "kind": "click", "x": 115, "y": 145, "t": 3.0},
    ]
    (recording / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n"
    )
    (recording / "meta.json").write_text(
        json.dumps(
            {
                "id": "param-search-regression",
                "created_at": "2026-11-03T12:00:00+00:00",
                "viewport": [1280, 800],
                "params": {"patient_first": "Neil"},
            }
        )
    )

    workflow = compile_recording(recording, tmp_path / "bundle", name="param-search")
    for step in workflow.steps:
        assert "Patient: Neil Sorenson (1984-03-12)" not in _text_checks(step)


def test_irreversible_save_step_never_suppresses_confirmation_text(
    tmp_path: Path, monkeypatch
) -> None:
    compiler_mod = importlib.import_module("openadapt_flow.compiler.compile")
    before_save = [
        _line("Neil", 24, 138, w=60),
        _line("Sorenson", 215, 138, w=80),
        _line("1984-03-12", 410, 138, w=95),
        _line("Save Note", 532, 481, w=90),
    ]
    after_save = [
        *before_save,
        _line("Saved note for Neil Sorenson", 22, 540, w=260),
    ]
    f_before = _render_frame(before_save, marker_color=244)
    f_after = _render_frame(after_save, marker_color=245)
    _install_controlled_ocr(
        monkeypatch, compiler_mod, {f_before: before_save, f_after: after_save}
    )

    recording = tmp_path / "recording"
    (recording / "frames").mkdir(parents=True)
    for idx, (b, a) in enumerate([(f_before, f_after), (f_after, f_after)]):
        (recording / "frames" / f"{idx:04d}_before.png").write_bytes(b)
        (recording / "frames" / f"{idx:04d}_after.png").write_bytes(a)

    events = [
        {"i": 0, "kind": "click", "x": 560, "y": 490, "t": 1.0},
        {"i": 1, "kind": "click", "x": 115, "y": 145, "t": 2.0},
    ]
    (recording / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n"
    )
    (recording / "meta.json").write_text(
        json.dumps(
            {
                "id": "save-keeps-confirmation",
                "created_at": "2026-11-03T12:00:00+00:00",
                "viewport": [1280, 800],
                "params": {},
            }
        )
    )

    workflow = compile_recording(recording, tmp_path / "bundle", name="save-confirm")
    save_step = workflow.steps[0]
    assert _text_checks(save_step) == ["Saved note for Neil Sorenson"]


def _decoy_evaluator() -> Replayer:
    evaluator = Replayer.__new__(Replayer)
    evaluator.backend = object()
    evaluator.vision = vision
    evaluator.governed_authorization = None
    evaluator._pc_page_scale = None
    return evaluator


def _compile_notes(bundle: Path) -> list[dict]:
    # Under OPENADAPT_TEST_DEFAULT_AT_REST=1 the bundle is sealed at rest.
    return json.loads(sealed_set.read_text(bundle / "compile_notes.json"))["changes"]


def test_row_click_with_own_new_text_keeps_selected_header_check(
    tmp_path: Path, monkeypatch
) -> None:
    """Grok's repro: the row click also shows a new panel heading."""

    compiler_mod = importlib.import_module("openadapt_flow.compiler.compile")
    before_type = [
        _line("Search", 538, 46, w=60),
        _line("James", 24, 138, w=60),
        _line("Alvarez", 215, 138, w=80),
        _line("1981-05-21", 410, 138, w=95),
        _line("Patient: James Alvarez (1981-05-21)", 230, 319, w=280),
    ]
    after_type = [
        _line("Neil", 20, 46, w=45),
        _line("Search", 538, 46, w=60),
        _line("Neil", 24, 138, w=60),
        _line("Sorenson", 215, 138, w=80),
        _line("1984-03-12", 410, 138, w=95),
        _line("Patient: Neil Sorenson (1984-03-12)", 230, 319, w=280),
    ]
    after_row = [*after_type, _line("Visit notes", 230, 400, w=120)]
    f_before = _render_frame(before_type, marker_color=244)
    f_after = _render_frame(after_type, marker_color=245)
    f_row = _render_frame(after_row, marker_color=246)
    _install_controlled_ocr(
        monkeypatch,
        compiler_mod,
        {f_before: before_type, f_after: after_type, f_row: after_row},
    )

    recording = tmp_path / "recording"
    (recording / "frames").mkdir(parents=True)
    for idx, (b, a) in enumerate([(f_before, f_after), (f_after, f_row)]):
        (recording / "frames" / f"{idx:04d}_before.png").write_bytes(b)
        (recording / "frames" / f"{idx:04d}_after.png").write_bytes(a)
    events = [
        {"i": 0, "kind": "type", "text": "Neil", "t": 1.0},
        {"i": 1, "kind": "click", "x": 115, "y": 145, "t": 2.0},
    ]
    (recording / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n"
    )
    (recording / "meta.json").write_text(
        json.dumps(
            {
                "id": "row-click-own-text",
                "created_at": "2026-11-03T12:00:00+00:00",
                "viewport": [1280, 800],
                "params": {},
            }
        )
    )

    bundle = tmp_path / "bundle"
    workflow = compile_recording(recording, bundle, name="row-own-text")
    type_step, row_step = workflow.steps
    header = "Patient: Neil Sorenson (1984-03-12)"
    assert header not in _text_checks(type_step)
    row_texts = _text_checks(row_step)
    assert "Visit notes" in row_texts
    assert header in row_texts
    assert any(
        note["change"] == "selection_check_deferred" and note["step"] == row_step.id
        for note in _compile_notes(bundle)
    )

    evaluator = _decoy_evaluator()
    row_text_pcs = [
        pc for pc in row_step.expect if pc.kind is PostconditionKind.TEXT_PRESENT
    ]
    header_pc = next(pc for pc in row_text_pcs if pc.text == header)

    def screen(header_text: str) -> bytes:
        return _render_frame(
            [
                _line("Neil", 23, 138, w=40),
                _line("Anderson", 219, 138, w=90),
                _line("1978-06-04", 414, 136, w=90),
                _line("Neil", 23, 178, w=40),
                _line("Sorenson", 219, 178, w=90),
                _line("1984-03-12", 414, 176, w=90),
                _line(header_text, 230, 319, w=300),
                _line("Visit notes", 230, 400, w=120),
            ]
        )

    # The recorded selection passes every row-click check.
    assert all(
        evaluator._postcondition_passes(pc, f_row, bundle, {}) for pc in row_text_pcs
    )
    # Decoy selected with the same panel heading: the row click halts.
    decoy = screen("Patient: Neil Anderson (1978-06-04)")
    assert not all(
        evaluator._postcondition_passes(pc, decoy, bundle, {}) for pc in row_text_pcs
    )
    assert not evaluator._postcondition_passes(header_pc, decoy, bundle, {})
    # Near siblings that the fuzzy match would pass: a different date or a
    # one-letter name change must halt too.
    for sibling in (
        "Patient: Neil Sorenson (1999-01-01)",
        "Patient: Neil Sorensen (1986-07-09)",
    ):
        assert not evaluator._postcondition_passes(
            header_pc, screen(sibling), bundle, {}
        ), sibling


def test_parameterized_row_click_records_dropped_selection_check(
    tmp_path: Path, monkeypatch
) -> None:
    compiler_mod = importlib.import_module("openadapt_flow.compiler.compile")
    before_search = [
        _line("Search", 538, 46, w=60),
        _line("James", 24, 138, w=60),
        _line("Alvarez", 215, 138, w=80),
        _line("1981-05-21", 410, 138, w=95),
        _line("Patient: James Alvarez (1981-05-21)", 230, 319, w=280),
    ]
    after_search = [
        _line("Search", 538, 46, w=60),
        _line("Neil", 24, 138, w=60),
        _line("Sorenson", 215, 138, w=80),
        _line("1984-03-12", 410, 138, w=95),
        _line("Patient: Neil Sorenson (1984-03-12)", 230, 319, w=280),
    ]
    f_before = _render_frame(before_search, marker_color=244)
    f_after = _render_frame(after_search, marker_color=245)
    _install_controlled_ocr(
        monkeypatch, compiler_mod, {f_before: before_search, f_after: after_search}
    )

    recording = tmp_path / "recording"
    (recording / "frames").mkdir(parents=True)
    for idx, (b, a) in enumerate([(f_before, f_after), (f_after, f_after)]):
        (recording / "frames" / f"{idx:04d}_before.png").write_bytes(b)
        (recording / "frames" / f"{idx:04d}_after.png").write_bytes(a)
    events = [
        {"i": 0, "kind": "click", "x": 560, "y": 56, "t": 1.0},
        {"i": 1, "kind": "click", "x": 115, "y": 145, "t": 2.0},
    ]
    (recording / "events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n"
    )
    (recording / "meta.json").write_text(
        json.dumps(
            {
                "id": "param-row-click",
                "created_at": "2026-11-03T12:00:00+00:00",
                "viewport": [1280, 800],
                "params": {},
            }
        )
    )

    # Induction sets target_param after compile; set it where the compiler
    # looks ahead, so the row click is parameterized when the echo is found.
    real_detect = compiler_mod.auto_selected_detail_lines

    def detect_parameterized(step, event, next_step, *args, **kwargs):
        if next_step is not None:
            next_step.target_param = "patient"
        return real_detect(step, event, next_step, *args, **kwargs)

    monkeypatch.setattr(
        compiler_mod, "auto_selected_detail_lines", detect_parameterized
    )

    bundle = tmp_path / "bundle"
    workflow = compile_recording(recording, bundle, name="param-row")
    search_step, row_step = workflow.steps
    header = "Patient: Neil Sorenson (1984-03-12)"
    assert header not in _text_checks(search_step)
    assert header not in _text_checks(row_step)
    assert any(
        note["change"] == "selection_check_dropped"
        and note["step"] == search_step.id
        and note["row_step"] == row_step.id
        for note in _compile_notes(bundle)
    )
