"""Landing-zone witness: look under a proposed point right before clicking it.

A visual locator can hand back a point that was right at another zoom, on
another layout, or a moment ago. These tests draw two synthetic screens (a
light form and a dark, dense order table), propose good and bad points on
them, and check that ``enforce`` mode sends no click at a bad one.
"""

from __future__ import annotations

import io
import json
import statistics
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFont

import openadapt_flow.vision as vision
from openadapt_flow.ir import (
    ActionKind,
    Anchor,
    Resolution,
    Step,
    StepResult,
    Workflow,
)
from openadapt_flow.runtime.grounder import GrounderMatch
from openadapt_flow.runtime.replay.landing_zone_witness import (
    label_present,
    verify_landing_zone,
)
from openadapt_flow.runtime.replayer import Replayer

SIZE = (900, 600)
OPEN = (120, 200, 150, 44)  # x, y, w, h at 100%
DELETE = (290, 200, 150, 44)
BANNER = (0, 0, 900, 60)
ZOOMS = (1.0, 1.1, 1.25, 1.5)


def _png(img: Image.Image) -> bytes:
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def _centre(box: tuple[int, int, int, int], zoom: float = 1.0) -> tuple[int, int]:
    x, y, w, h = box
    return round((x + w / 2) * zoom), round((y + h / 2) * zoom)


def _form(
    zoom: float = 1.0,
    *,
    label: Optional[str] = "Open chart",
    record: str = "Order 48213   Northwind Traders",
) -> bytes:
    """A light form drawn at ``zoom``, like a browser at that page zoom."""
    img = Image.new("RGB", SIZE, (246, 247, 249))
    d = ImageDraw.Draw(img)

    def box(b: tuple[int, int, int, int]) -> tuple[float, ...]:
        x, y, w, h = b
        return (x * zoom, y * zoom, (x + w) * zoom, (y + h) * zoom)

    font = ImageFont.load_default(16 * zoom)
    d.rectangle(box((0, 0, 900, 60)), fill=(30, 41, 59))
    d.text((20 * zoom, 20 * zoom), record, fill="white", font=font)
    for area, text, fill in (
        (OPEN, label, (37, 99, 235)),
        (DELETE, "Delete", (185, 28, 28)),
    ):
        if text is None:
            continue
        d.rectangle(box(area), fill=fill)
        d.text(_centre(area, zoom), text, fill="white", font=font, anchor="mm")
    return _png(img)


def _crop(png: bytes, box: tuple[int, int, int, int]) -> bytes:
    x, y, w, h = box
    return _png(Image.open(io.BytesIO(png)).crop((x, y, x + w, y + h)))


def _reads(text: str) -> Callable[[bytes], str]:
    return lambda _png_bytes: text


# -- each reason --------------------------------------------------------------


def test_label_at_the_point_is_corroborated():
    got = verify_landing_zone(
        _form(), _centre(OPEN), expected_text="open  CHART", ocr_fn=_reads("Open chart")
    )
    assert (got.corroborated, got.reason) == (True, "corroborated")
    assert got.observed_text == "Open chart" and got.patch_similarity is None
    assert got.crop_region == (147, 174, 96, 96)


@pytest.mark.parametrize("point", [(-1, 5), (5, -1), (900, 5), (5, 600)])
def test_point_off_the_frame(point):
    got = verify_landing_zone(_form(), point, reference_crop_png=_crop(_form(), OPEN))
    assert (got.corroborated, got.reason) == (False, "out_of_bounds")


def test_empty_background():
    got = verify_landing_zone(
        _form(), (700, 450), expected_text="Open chart", ocr_fn=_reads("Open chart")
    )
    assert (got.corroborated, got.reason) == (False, "blank_landing_zone")
    assert got.background_std == 0.0 and got.edge_density == 0.0


def test_a_swapped_record_is_caught_before_the_target_is_looked_at():
    checked, live = _form(), _form(record="Invoice 7   Contoso Limited, overdue")
    got = verify_landing_zone(
        live,
        _centre(OPEN),
        expected_text="Open chart",
        ocr_fn=_reads("Open chart"),
        identity_region=BANNER,
        reference_identity_png=_crop(checked, BANNER),
    )
    assert (got.corroborated, got.reason) == (False, "identity_changed")
    assert got.identity_similarity is not None and got.identity_similarity < 0.85
    assert got.observed_text is None


def test_the_same_record_passes_the_identity_check():
    got = verify_landing_zone(
        _form(),
        _centre(OPEN),
        reference_crop_png=_crop(_form(), OPEN),
        identity_region=BANNER,
        reference_identity_png=_crop(_form(), BANNER),
    )
    assert got.corroborated and got.identity_similarity == pytest.approx(1.0)


def test_identity_of_another_size_or_off_screen_is_a_change():
    for region in ((0, 0, 400, 60), (2000, 0, 900, 60)):
        got = verify_landing_zone(
            _form(),
            _centre(OPEN),
            reference_crop_png=_crop(_form(), OPEN),
            identity_region=region,
            reference_identity_png=_crop(_form(), BANNER),
        )
        assert got.reason == "identity_changed"


def test_a_wrong_label_is_not_outvoted_by_a_matching_crop():
    got = verify_landing_zone(
        _form(),
        _centre(OPEN),
        reference_crop_png=_crop(_form(), OPEN),  # would score 1.0
        expected_text="Open chart",
        ocr_fn=_reads("Delete"),
    )
    assert (got.corroborated, got.reason) == (False, "label_mismatch")


def test_a_reader_that_fails_does_not_corroborate():
    def broken(_png_bytes: bytes) -> str:
        raise RuntimeError("engine unavailable")

    got = verify_landing_zone(
        _form(), _centre(OPEN), expected_text="Open chart", ocr_fn=broken
    )
    assert (got.reason, got.observed_text) == ("label_mismatch", None)


def test_a_point_that_does_not_look_like_the_target():
    rng = np.random.default_rng(0)
    noise = _png(Image.fromarray(rng.integers(0, 255, (44, 150, 3), dtype=np.uint8)))
    got = verify_landing_zone(_form(), _centre(OPEN), reference_crop_png=noise)
    assert (got.corroborated, got.reason) == (False, "patch_mismatch")


def test_a_flat_reference_matches_nothing():
    flat = _png(Image.new("RGB", (150, 44), (37, 99, 235)))
    got = verify_landing_zone(_form(), _centre(OPEN), reference_crop_png=flat)
    assert (got.reason, got.patch_similarity) == ("patch_mismatch", 0.0)


@pytest.mark.parametrize(
    "inputs",
    [
        {},
        {"expected_text": "Open chart"},  # nothing to read it with
        {"ocr_fn": _reads("Open chart")},  # nothing to look for
        {"expected_text": "  ", "ocr_fn": _reads("Open chart")},
    ],
)
def test_nothing_to_check_against_is_not_corroboration(inputs):
    got = verify_landing_zone(_form(), _centre(OPEN), **inputs)
    assert (got.corroborated, got.reason) == (False, "no_corroboration_signal")


def test_unreadable_images():
    assert verify_landing_zone(b"", (5, 5)).reason == "invalid_frame"
    for junk in (b"", b"junk"):
        got = verify_landing_zone(_form(), _centre(OPEN), reference_crop_png=junk)
        assert (got.corroborated, got.reason) == (False, "invalid_frame")
    assert verify_landing_zone(b"not a png", (5, 5)).reason == "invalid_frame"


def test_evidence_is_plain_json():
    got = verify_landing_zone(
        _form(),
        _centre(OPEN),
        reference_crop_png=_crop(_form(), OPEN),
        identity_region=BANNER,
        reference_identity_png=_crop(_form(), BANNER),
        mode="observe",
    )
    data = json.loads(json.dumps(got.to_dict()))
    assert data == got.to_dict()
    assert data["mode"] == "observe" and data["proposed_point"] == [195, 222]


@pytest.mark.parametrize(
    ("expected", "observed", "found"),
    [
        ("Save", "Save", True),
        ("Open chart", "OpenChart", True),  # OCR dropped the space
        ("Open chart", "Open\nchart", True),  # wrapped
        ("Save", "Unsaved", False),
        ("OK", "Book", False),
        ("Open chart", "Open", False),
        ("Open chart", "chart Open", False),
        ("Save", "", False),
    ],
)
def test_labels_match_on_whole_words(expected, observed, found):
    assert label_present(expected, observed) is found


# -- zoom drift ---------------------------------------------------------------


@pytest.mark.parametrize("zoom", ZOOMS)
def test_the_recorded_crop_matches_the_button_at_each_zoom(zoom):
    got = verify_landing_zone(
        _form(zoom), _centre(OPEN, zoom), reference_crop_png=_crop(_form(), OPEN)
    )
    assert got.corroborated, got


@pytest.mark.parametrize(
    ("zoom", "reason"),
    [(1.1, "label_mismatch"), (1.25, "label_mismatch"), (1.5, "blank_landing_zone")],
)
def test_the_recorded_point_is_rejected_once_the_page_is_zoomed(zoom, reason):
    # DELETE's 100% point. Zoomed, the page has slid out from under it.
    stale = _centre(DELETE)
    ocr = Replayer(_Backend([_form()]), vision=vision)._text_at
    live = _form(zoom)
    got = verify_landing_zone(
        live, stale, expected_text="Delete", ocr_fn=lambda _c: ocr(live, stale)
    )
    assert (got.corroborated, got.reason) == (False, reason)


def test_a_stale_point_on_empty_page_is_blank():
    got = verify_landing_zone(
        _form(0.5), _centre(DELETE, 1.5), reference_crop_png=_crop(_form(), DELETE)
    )
    assert got.reason == "blank_landing_zone"


def test_a_point_beside_the_target_does_not_match_its_crop():
    # The target is inside the 96 px square, but the click would miss it.
    x, y = _centre(OPEN)
    crop = _crop(_form(), OPEN)
    for point in ((x, y + 40), (x, y - 40), (x + 90, y)):
        got = verify_landing_zone(_form(), point, reference_crop_png=crop)
        assert (got.corroborated, got.reason) == (False, "patch_mismatch"), point


# -- through the replayer -----------------------------------------------------


class _Backend:
    """Serves a scripted frame sequence; records clicks."""

    viewport = SIZE

    def __init__(self, frames: list[bytes]):
        self.frames = list(frames)
        self.shots = 0
        self.clicks: list[tuple[int, int]] = []

    def screenshot(self) -> bytes:
        frame = self.frames[min(self.shots, len(self.frames) - 1)]
        self.shots += 1
        return frame

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        self.clicks.append((x, y))

    def right_click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))

    def drag(self, x: int, y: int, end_x: int, end_y: int) -> None:
        self.clicks.append((x, y))

    def type_text(self, text: str) -> None:
        pass

    def press(self, key: str) -> None:
        pass

    def scroll(self, dx: int, dy: int) -> None:
        pass


def _act(
    tmp_path: Path,
    point: tuple[int, int],
    *,
    mode: Optional[str] = "enforce",
    frames: Optional[list[bytes]] = None,
    checked: Optional[bytes] = None,
    rung: str = "grounder",
    action: ActionKind = ActionKind.CLICK,
    label: Optional[str] = "Open chart",
    identifier_region: Optional[tuple[int, int, int, int]] = None,
    **step_fields,
):
    (tmp_path / "templates").mkdir(exist_ok=True)
    (tmp_path / "templates" / "t.png").write_bytes(_crop(_form(), OPEN))
    step = Step(
        id="step_000",
        intent="open the chart",
        action=action,
        anchor=Anchor(
            template="templates/t.png",
            region=OPEN,
            click_point=_centre(OPEN),
            ocr_text=label,
            identifier_region=identifier_region,
        ),
        **step_fields,
    )
    checked = checked or _form()
    backend = _Backend(frames or [checked])
    kwargs = {} if mode is None else {"landing_zone_witness_mode": mode}
    replayer = Replayer(backend, vision=vision, **kwargs)
    replayer._active_delivery_region = None
    result = StepResult(step_id=step.id, intent=step.intent, ok=False)
    error = replayer._act(
        step,
        Resolution(rung=rung, point=point, confidence=0.9, elapsed_ms=1.0),
        {},
        workflow=Workflow(name="w", params={}, steps=[step]),
        step_index=0,
        bundle_dir=tmp_path,
        before_png=checked,
        result=result,
        run_dir=tmp_path / "run",
    )
    return error, result, backend


MISSES = {
    "blank_landing_zone": (700, 450),
    "label_mismatch": _centre(DELETE),
    "out_of_bounds": (5000, 10),
}


@pytest.mark.parametrize("action", [ActionKind.CLICK, ActionKind.DOUBLE_CLICK])
@pytest.mark.parametrize("reason", MISSES)
def test_enforce_sends_no_click_at_a_bad_point(tmp_path, reason, action):
    error, result, backend = _act(tmp_path, MISSES[reason], action=action)
    assert backend.clicks == []
    assert error is not None and reason in error and "no click was sent" in error
    assert result.safety_halt and result.failure_category == "safety_halt"
    [evidence] = result.landing_zone_witness
    assert evidence["reason"] == reason and evidence["corroborated"] is False
    assert not result.delivery_attempted


def test_enforce_covers_a_right_click(tmp_path):
    _, _, missed = _act(tmp_path, (700, 450), action=ActionKind.RIGHT_CLICK)
    assert missed.clicks == []
    error, _, hit = _act(tmp_path, _centre(OPEN), action=ActionKind.RIGHT_CLICK)
    assert error is None and hit.clicks == [_centre(OPEN)]


def test_enforce_covers_the_click_that_focuses_a_field(tmp_path):
    error, result, backend = _act(
        tmp_path, (700, 450), action=ActionKind.TYPE, text="hello"
    )
    assert backend.clicks == [] and error is not None
    assert result.landing_zone_witness[0]["reason"] == "blank_landing_zone"


def test_enforce_covers_a_drag(tmp_path):
    error, _, backend = _act(tmp_path, (700, 450), action=ActionKind.DRAG)
    assert backend.clicks == []
    assert error is not None and "blank_landing_zone" in error


def test_a_drag_checks_where_it_drops_too(tmp_path, monkeypatch):
    drop = Resolution(rung="grounder", point=(700, 450), confidence=0.9, elapsed_ms=1.0)
    monkeypatch.setattr(
        Replayer, "_resolve_drag_end", lambda *_a, **_k: (drop, None, None)
    )
    end = Anchor(
        template="templates/t.png",
        region=OPEN,
        click_point=_centre(OPEN),
        ocr_text="Open chart",
    )
    error, result, backend = _act(
        tmp_path, _centre(OPEN), action=ActionKind.DRAG, drag_end_anchor=end
    )
    assert backend.clicks == []
    assert error is not None and "blank_landing_zone" in error
    assert [e["corroborated"] for e in result.landing_zone_witness] == [True, False]


def test_a_click_bound_to_a_leased_frame_is_checked_on_that_frame(
    tmp_path, monkeypatch
):
    # Taking another frame could disturb the lease, so none is taken.
    monkeypatch.setattr(
        Replayer, "_step_requires_remote_guarded_actuation", lambda *_a: True
    )
    error, result, backend = _act(tmp_path, (700, 450))
    assert backend.clicks == [] and backend.shots == 0
    assert error is not None and "blank_landing_zone" in error
    assert result.landing_zone_witness[0]["identity_similarity"] is None


@pytest.mark.parametrize("reason", MISSES)
def test_observe_records_the_miss_and_clicks_as_before(tmp_path, reason):
    off_error, off_result, off = _act(tmp_path, MISSES[reason], mode="off")
    error, result, backend = _act(tmp_path, MISSES[reason], mode="observe")
    assert (
        (error, backend.clicks) == (off_error, off.clicks) == (None, [MISSES[reason]])
    )
    assert result.safety_halt == off_result.safety_halt
    assert result.landing_zone_witness[0]["reason"] == reason


def test_enforce_clicks_a_good_point_on_an_unchanged_record(tmp_path):
    error, result, backend = _act(tmp_path, _centre(OPEN), identifier_region=BANNER)
    assert error is None and backend.clicks == [_centre(OPEN)]
    [evidence] = result.landing_zone_witness
    assert evidence["corroborated"] is True
    assert evidence["identity_similarity"] == pytest.approx(1.0)


def test_enforce_clicks_a_good_point_with_no_label_by_its_crop(tmp_path):
    error, result, backend = _act(tmp_path, _centre(OPEN), label=None)
    assert error is None and backend.clicks == [_centre(OPEN)]
    assert result.landing_zone_witness[0]["patch_similarity"] > 0.9


def test_a_record_swapped_before_focusing_a_field_stops_the_step(tmp_path):
    error, result, backend = _act(
        tmp_path,
        _centre(OPEN),
        action=ActionKind.TYPE,
        text="hello",
        frames=[_form(record="Invoice 7   Contoso Limited, overdue")],
        identifier_region=BANNER,
    )
    assert backend.clicks == []
    assert error is not None and "identity_changed" in error
    assert result.landing_zone_witness[0]["identity_similarity"] < 0.85


def test_the_label_must_be_at_the_point_not_beside_it(tmp_path):
    x, y = _centre(OPEN)
    for point in ((x, y + 40), (x + 90, y)):
        error, result, backend = _act(tmp_path, point)
        assert backend.clicks == [], point
        assert result.landing_zone_witness[0]["reason"] == "label_mismatch"


def test_off_is_the_default_and_takes_no_extra_frame(tmp_path):
    error, result, backend = _act(tmp_path, (700, 450), mode=None)
    assert error is None and backend.clicks == [(700, 450)]
    assert backend.shots == 1  # the check-to-click guard's own frame
    assert "landing_zone_witness" not in result.model_dump()


def test_other_rungs_are_left_alone(tmp_path):
    error, result, backend = _act(tmp_path, (700, 450), rung="ocr")
    assert error is None and backend.clicks == [(700, 450)]
    assert result.landing_zone_witness == []


def test_a_misspelt_mode_is_refused():
    with pytest.raises(ValueError, match="landing_zone_witness_mode"):
        Replayer(
            _Backend([_form()]),
            vision=vision,
            landing_zone_witness_mode="enforced",  # type: ignore[arg-type]
        )


class _StubGrounder:
    MAY_EGRESS = False

    def __init__(self, point: tuple[int, int]):
        self.point = point

    def locate(self, screen_png, intent, ocr_text=None):
        x, y = self.point
        return GrounderMatch(
            point=self.point, region=(x - 20, y - 10, 40, 20), confidence=0.9
        )


@pytest.mark.parametrize(
    ("mode", "clicks"), [("enforce", []), ("observe", [_centre(DELETE)])]
)
def test_a_whole_run_with_a_grounder_that_guesses_wrong(tmp_path, mode, clicks):
    """Real resolver and real OCR: the target is gone, so the grounder guesses."""
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "t.png").write_bytes(_crop(_form(), OPEN))
    step = Step(
        id="step_000",
        intent="open the chart",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/t.png",
            region=OPEN,
            click_point=_centre(OPEN),
            ocr_text="Open chart",
        ),
    )
    backend = _Backend([_form(label=None)])
    report = Replayer(
        backend,
        vision=vision,
        grounder=_StubGrounder(_centre(DELETE)),
        poll_interval_s=0.01,
        landing_zone_witness_mode=mode,
    ).run(
        Workflow(name="w", params={}, steps=[step]),
        params={},
        bundle_dir=tmp_path,
        run_dir=tmp_path / "run",
    )
    assert backend.clicks == clicks
    [result] = report.results
    assert result.resolution is not None and result.resolution.rung == "grounder"
    [evidence] = result.landing_zone_witness
    assert evidence["reason"] == "label_mismatch"
    assert "delete" in evidence["observed_text"].lower()
    assert result.ok is (mode == "observe")


# -- a second, different screen: a dark, dense order table --------------------

ROW_H = 24
ROWS = 30
TABLE_SIZE = (1920, 1080)


def _row_point(row: int) -> tuple[int, int]:
    return 1500, 100 + row * ROW_H + ROW_H // 2


def _table() -> bytes:
    img = Image.new("RGB", TABLE_SIZE, (17, 24, 39))
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default(13)
    for row in range(ROWS):
        y = _row_point(row)[1]
        d.line((40, y + 12, 1700, y + 12), fill=(55, 65, 81))
        cells = ((60, f"PO-{7000 + row * 37}"), (400, f"{row * 13 + 5} units"))
        for x, text in cells:
            d.text((x, y), text, fill=(209, 213, 219), font=font, anchor="lm")
        d.text(
            _row_point(row),
            "Ship" if row % 2 else "Hold",
            fill=(147, 197, 253),
            font=font,
            anchor="mm",
        )
    return _png(img)


def test_dense_dark_table_tells_adjacent_rows_apart():
    live = _table()
    read = Replayer(_Backend([live]), vision=vision)._text_at
    for row in (4, 5, 10, 11):
        point = _row_point(row)
        for wanted in ("Ship", "Hold"):
            got = verify_landing_zone(
                live, point, expected_text=wanted, ocr_fn=lambda _c: read(live, point)
            )
            assert got.corroborated is (wanted == ("Ship" if row % 2 else "Hold")), got
    blank = verify_landing_zone(live, (1850, 900), expected_text="Ship", ocr_fn=read)
    assert blank.reason == "blank_landing_zone"


def test_the_pixel_checks_take_under_50_ms_on_a_full_hd_frame():
    """Everything but the text read, whose time belongs to the OCR engine."""
    live = _table()
    x, y = _row_point(5)
    banner = (0, 88, 1920, ROW_H)

    def once() -> float:
        got = verify_landing_zone(
            live,
            (x, y),
            reference_crop_png=_crop(live, (x - 80, y - 32, 160, 64)),
            identity_region=banner,
            reference_identity_png=_crop(live, banner),
        )
        assert got.corroborated
        return got.latency_ms

    once()  # warm up
    assert statistics.median(once() for _ in range(11)) < 50.0
