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
from PIL import Image, ImageDraw, ImageFont, ImageOps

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


def test_identity_of_another_size_off_screen_or_blank_is_refused():
    for region, reason in (
        ((0, 0, 400, 60), "identity_changed"),
        ((2000, 0, 900, 60), "identity_unavailable"),
        ((0, -1, 900, 60), "identity_unavailable"),
        ((1, 0, 900, 60), "identity_unavailable"),
        ((0, 400, 900, 60), "identity_unavailable"),  # empty page
    ):
        got = verify_landing_zone(
            _form(),
            _centre(OPEN),
            reference_crop_png=_crop(_form(), OPEN),
            identity_region=region,
            reference_identity_png=_crop(_form(), BANNER),
        )
        assert (got.corroborated, got.reason) == (False, reason), region


def test_a_blank_recorded_identity_is_no_evidence():
    page = (0, 400, 900, 60)
    got = verify_landing_zone(
        _form(),
        _centre(OPEN),
        reference_crop_png=_crop(_form(), OPEN),
        identity_region=page,
        reference_identity_png=_crop(_form(), page),  # equal, and equally empty
    )
    assert (got.corroborated, got.reason) == (False, "identity_unavailable")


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
    assert (got.reason, got.observed_text) == ("evidence_unavailable", None)
    assert (got.corroborated, got.status) == (False, "not_checked")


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
        # Part of what is written there is another label (P1.1).
        ("Save", "Do not Save", False),
        ("Save", "Do not\nSave", False),
        ("Delete", "Delete all", False),
        ("Delete", "Delete\nall", False),
        ("Save", "SAVE :", True),
        # One character, digits, symbols and other scripts count (P1.2).
        ("1", "1", True),
        ("1", "2", False),
        ("12", "1 2", False),
        ("1.5", "15", False),
        ("C++", "C", False),
        ("-1", "\N{MINUS SIGN}1", True),
        ("保存", "保存", True),
        ("保存", "删除", False),
        ("Удалить", "Удалить все", False),
        ("हाँ", "हूँ", False),
        # So does a label that is only a symbol.
        ("+", "+", True),
        ("+", "-", False),
        (">", "<", False),
        ("!", "?", False),
        ("?", "\N{FULLWIDTH QUESTION MARK}", True),
        ("*", ":", False),
        ("*", "", False),
        ("...", ".", False),
        ("Save", "Save\n+", False),
    ],
)
def test_the_whole_label_must_match(expected, observed, found):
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
        self.events: list[tuple] = []  # every input edge, in order

    def screenshot(self) -> bytes:
        frame = self.frames[min(self.shots, len(self.frames) - 1)]
        self.shots += 1
        return frame

    def click(self, x: int, y: int, *, double: bool = False) -> None:
        self.clicks.append((x, y))
        self.events.append(("click", x, y))

    def right_click(self, x: int, y: int) -> None:
        self.clicks.append((x, y))
        self.events.append(("right_click", x, y))

    def drag(self, x: int, y: int, end_x: int, end_y: int) -> None:
        self.clicks.append((x, y))
        self.events.append(("drag", x, y, end_x, end_y))

    def type_text(self, text: str) -> None:
        self.events.append(("type", text))

    def press(self, key: str) -> None:
        self.events.append(("press", key))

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
    backend: Optional["_Backend"] = None,
    crop: Optional[bytes] = None,
    reader=vision,
    **step_fields,
):
    (tmp_path / "templates").mkdir(exist_ok=True)
    (tmp_path / "templates" / "t.png").write_bytes(crop or _crop(_form(), OPEN))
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
    backend = backend or _Backend(frames or [checked])
    kwargs = {} if mode is None else {"landing_zone_witness_mode": mode}
    replayer = Replayer(backend, vision=reader, **kwargs)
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


def _drag(
    tmp_path,
    monkeypatch,
    start,
    drop,
    *,
    backend=None,
    mode="enforce",
    rungs=("grounder", "grounder"),
    **act_fields,
):
    """Drag from OPEN to DELETE; ``backend.dropping`` runs as the end resolves."""
    backend = backend or _Backend([_form()])

    def resolve_end(*_a, **_k):
        getattr(backend, "dropping", lambda: None)()
        end = Resolution(rung=rungs[1], point=drop, confidence=0.9, elapsed_ms=1.0)
        return end, None, None

    monkeypatch.setattr(Replayer, "_resolve_drag_end", resolve_end)
    end_anchor = Anchor(
        template="templates/t.png",
        region=DELETE,
        click_point=_centre(DELETE),
        ocr_text="Delete",
    )
    return _act(
        tmp_path,
        start,
        action=ActionKind.DRAG,
        drag_end_anchor=end_anchor,
        backend=backend,
        mode=mode,
        rung=rungs[0],
        **act_fields,
    )


def test_enforce_covers_a_drag(tmp_path, monkeypatch):
    error, _, backend = _drag(tmp_path, monkeypatch, (700, 450), _centre(DELETE))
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


@pytest.mark.parametrize(("label", "clicked"), [("Ship", True), ("Hold", False)])
def test_enforce_on_the_table_clicks_only_the_row_with_the_label(
    tmp_path, label, clicked
):
    point = _row_point(5)  # this row says "Ship"
    error, result, backend = _act(tmp_path, point, checked=_table(), label=label)
    assert backend.clicks == ([point] if clicked else []), (error, result)
    assert result.landing_zone_witness[0]["corroborated"] is clicked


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


# -- fail-open cases found in review ------------------------------------------
#
# Each asserts what the backend received, the evidence kept and the refusal.


def _refused(error, result, reason: str) -> None:
    assert error is not None and f"({reason})" in error, error
    assert result.safety_halt is True and result.failure_category == "safety_halt"
    assert reason in {e["reason"] for e in result.landing_zone_witness}


@pytest.mark.parametrize(
    ("wanted", "shown"),
    [
        ("Save", "Do not Save"),
        ("Save", "Do not\nSave"),
        ("Delete", "Delete all"),
        ("1", "2"),
    ],
)
def test_a_different_label_gets_no_click(tmp_path, wanted, shown):
    """P1.1, P1.2: with real OCR, and a crop that would have matched."""
    live = _form(label=shown)
    error, result, backend = _act(
        tmp_path, _centre(OPEN), checked=live, label=wanted, crop=_crop(live, OPEN)
    )
    assert backend.events == []
    _refused(error, result, "label_mismatch")
    [evidence] = result.landing_zone_witness
    assert evidence["observed_text"].split()[-1] in (
        *shown.split(),
        shown.replace(" ", ""),
    )
    assert evidence["patch_similarity"] is None  # the crop never stood in for it


def test_the_lower_line_of_a_wrapped_label_is_not_the_label(tmp_path):
    """P1.1: "Save" alone is under the point, but the button says more."""
    live, point = _form(label="Do not\nSave"), (195, 232)
    for wanted, events in (("Save", []), ("Do not Save", [("click", *point)])):
        error, result, backend = _act(tmp_path, point, checked=live, label=wanted)
        assert backend.events == events
        [evidence] = result.landing_zone_witness
        assert evidence["observed_text"].replace(" ", "") == "Donot\nSave"
        if not events:
            _refused(error, result, "label_mismatch")


@pytest.mark.parametrize("zoom", [1.0, 1.5, 2.0])
def test_a_label_taller_than_the_strip_is_read_whole(zoom):
    live = _form(zoom, label="Do\nnot\nSave")
    point = (round(195 * zoom), round(240 * zoom))  # on "Save"
    text = Replayer(_Backend([live]), vision=vision)._text_at(live, point)
    assert text.lower().split() == ["do", "not", "save"]


def _two_lines(style: str) -> bytes:
    img = Image.new("RGB", SIZE, (246, 247, 249))
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default(16)
    for text, y in (("Do not", 200), ("Save", 224)):
        if style == "buttons":
            d.rectangle((140, y - 11, 250, y + 11), fill=(37, 99, 235))
        d.text((195, y), text, font=font, anchor="mm", fill="black")
        if style == "underlined":
            half = d.textlength(text, font=font) / 2
            d.line((195 - half, y + 8, 195 + half, y + 8), fill="black")
        if style == "ruled":
            d.line((100, y + 12, 290, y + 12), fill=(200, 200, 200))
    return _png(img)


@pytest.mark.parametrize(
    ("style", "joined"),
    [("plain", True), ("underlined", True), ("ruled", False), ("buttons", False)],
)
def test_stacked_lines_are_one_label_unless_something_divides_them(style, joined):
    live = _two_lines(style)
    text = Replayer(_Backend([live]), vision=vision)._text_at(live, (195, 224))
    assert text.replace(" ", "") == ("Donot\nSave" if joined else "Save")


@pytest.mark.parametrize(
    ("wanted", "shown"), [("+", "-"), (">", "<"), ("!", "?"), ("-", "+")]
)
@pytest.mark.parametrize("read", [True, False])
def test_a_different_symbol_gets_no_click(tmp_path, wanted, shown, read):
    """P1.2: a symbol is compared, never left to a crop that looks alike.

    ``read=False`` uses the real engine, which may not see a lone symbol.
    """
    from openadapt_flow.vision.ocr import OcrLine

    line = OcrLine(text=shown, region=(155, 66, 10, 12), confidence=0.99)
    live = _form(label=shown)
    error, result, backend = _act(
        tmp_path,
        _centre(OPEN),
        checked=live,
        label=wanted,
        crop=_crop(live, OPEN),  # would match exactly
        reader=_Reader(lambda *_a, **_k: [line]) if read else vision,
    )
    assert backend.events == []
    _refused(error, result, "label_mismatch")
    [evidence] = result.landing_zone_witness
    assert (evidence["expected_text"], evidence["patch_similarity"]) == (wanted, None)


@pytest.mark.parametrize("symbol", ["+", "-", ">", "<", "!", "?"])
def test_the_same_symbol_is_clicked(tmp_path, symbol):
    from openadapt_flow.vision.ocr import OcrLine

    line = OcrLine(text=symbol, region=(155, 66, 10, 12), confidence=0.99)
    error, _, backend = _act(
        tmp_path,
        _centre(OPEN),
        checked=_form(label=symbol),
        label=symbol,
        reader=_Reader(lambda *_a, **_k: [line]),
    )
    assert error is None and backend.events == [("click", *_centre(OPEN))]


@pytest.mark.parametrize("label", ["1", "Save"])
def test_the_same_label_is_clicked_once(tmp_path, label):
    error, result, backend = _act(
        tmp_path, _centre(OPEN), checked=_form(label=label), label=label
    )
    assert error is None and backend.events == [("click", *_centre(OPEN))]
    [evidence] = result.landing_zone_witness
    assert (evidence["observed_text"], evidence["status"]) == (label, "held")


class _Reader:
    """The real vision module with another ``ocr``."""

    def __init__(self, ocr):
        self.ocr = ocr

    def __getattr__(self, name):
        return getattr(vision, name)


@pytest.mark.parametrize(("shown", "clicks"), [("保存", 1), ("删除", 0), ("", 0)])
def test_a_label_in_another_script_is_read_not_skipped(tmp_path, shown, clicks):
    from openadapt_flow.vision.ocr import OcrLine

    # The strip is cut 160 px left and 72 px above the point.
    line = OcrLine(text=shown, region=(140, 62, 40, 20), confidence=0.99)
    error, result, backend = _act(
        tmp_path,
        _centre(OPEN),
        label="保存",
        crop=_crop(_form(), OPEN),  # would match the screen
        reader=_Reader(lambda *_a, **_k: [line] if shown else []),
    )
    assert len(backend.events) == clicks
    assert result.landing_zone_witness[0]["patch_similarity"] is None
    if not clicks:
        _refused(error, result, "label_mismatch")


def test_a_label_with_no_reader_is_not_replaced_by_the_crop():
    got = verify_landing_zone(
        _form(),
        _centre(OPEN),
        expected_text="1",
        reference_crop_png=_crop(_form(), OPEN),
    )
    assert (got.corroborated, got.status) == (False, "not_checked")


def _table_without(row: int) -> bytes:
    """The table with one row's action erased; its rules and neighbours stay."""
    img = Image.open(io.BytesIO(_table()))
    x, y = _row_point(row)
    ImageDraw.Draw(img).rectangle((x - 40, y - 10, x + 40, y + 10), fill=(17, 24, 39))
    return _png(img)


@pytest.mark.parametrize("size", [(150, 44), (160, 64), (96, 96), (60, 24)])
@pytest.mark.parametrize("erased", [True, False])
@pytest.mark.parametrize(
    "off_centre",
    [(0, 0), (0, -10), (0, 10), (24, 0), (24, -10), (24, 10), (25, -10), (25, 10)],
)
def test_an_emptied_cell_gets_no_click(tmp_path, size, erased, off_centre):
    """P1.3: the rows and rules around the cell are not the target.

    A click recorded off the cell's centre (vertically and/or horizontally)
    has the next row's text near it; erasing the target must always refuse,
    while keeping the target must corroborate cleanly even on 60x24 crops.
    """
    x, y = _row_point(5)
    dx, dy = off_centre
    x += dx
    y += dy
    w, h = size
    box = (x - w // 2, y - h // 2, w, h)
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "t.png").write_bytes(_crop(_table(), box))
    step = Step(
        id="s",
        intent="open the chart",
        action=ActionKind.CLICK,
        anchor=Anchor(template="templates/t.png", region=box, click_point=(x, y)),
    )
    live = _table_without(5) if erased else _table()
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([live]), {"s": (x, y)}, "enforce"
    )
    [evidence] = result.landing_zone_witness
    if erased:
        assert backend.events == []
        assert evidence["patch_similarity"] < 0.2
        _refused(result.error, result, "patch_mismatch")
    else:
        assert backend.events == [("click", x, y)] and result.ok
        assert evidence["patch_similarity"] > 0.95


def test_gradient_wrapped_label_stays_joined_and_refuses_partial_match() -> None:
    """P1.1: a vertical gradient inside one button must not split 'Do not\\nSave'."""
    from openadapt_flow.runtime.replay.pixel_recheck import _same_label

    arr = np.zeros((100, 220, 3), dtype=np.uint8)
    # Smooth vertical gradient button across rows 15..85 (step ~2 per row)
    for row in range(15, 85):
        shade = int(40 + (row - 15) * 2.2)
        arr[row, 20:200] = (shade, shade + 10, min(255, shade + 20))
    box_top = (60, 26, 70, 18)
    box_bot = (70, 48, 50, 18)
    assert _same_label(box_top, box_bot, arr) is True


def test_stacked_differently_colored_buttons_do_not_merge() -> None:
    """Two stacked buttons with different background colors must stay separate."""
    from openadapt_flow.runtime.replay.pixel_recheck import _same_label

    arr = np.full((100, 220, 3), 245, dtype=np.uint8)
    arr[20:48, 30:190] = (180, 90, 40)  # top button ("Open")
    arr[48:76, 30:190] = (50, 140, 70)  # bottom button ("Chart")
    box_top = (70, 25, 60, 18)
    box_bot = (70, 53, 60, 18)
    assert _same_label(box_top, box_bot, arr) is False


def test_a_button_that_lost_its_text_gets_no_click(tmp_path):
    error, result, backend = _act(
        tmp_path, _centre(OPEN), checked=_form(label=""), label=None
    )
    assert backend.events == []
    _refused(error, result, "patch_mismatch")


def test_a_crop_with_nothing_at_the_click_is_no_evidence():
    x, y, w, h = OPEN
    plain = _png(
        Image.open(io.BytesIO(_form(label=""))).crop(
            (x - 9, y - 9, x + w + 9, y + h + 9)
        )
    )
    got = verify_landing_zone(
        _form(label=""), _centre(OPEN), reference_crop_png=plain
    )  # the button's outline matches exactly
    assert (got.reason, got.patch_similarity) == ("patch_mismatch", 0.0)


def test_swapped_light_and_dark_match_only_when_asked_for():
    def inverted(png: bytes) -> bytes:
        return _png(ImageOps.invert(Image.open(io.BytesIO(png)).convert("RGB")))

    x, y = _row_point(5)
    crop = _crop(_table(), (x - 75, y - 22, 150, 44))

    def look(live: bytes, **options) -> str:
        return verify_landing_zone(
            inverted(live), (x, y), reference_crop_png=crop, **options
        ).reason

    assert look(_table()) == "patch_mismatch"
    assert look(_table(), allow_inverted=True) == "corroborated"
    assert look(_table_without(5), allow_inverted=True) == "patch_mismatch"


def _run_grounded(tmp_path, steps, backend, points, mode, between=lambda _n: None):
    """A whole run in which a grounder places every anchored step.

    ``between(n)`` runs before the n-th time a target is located.
    """
    replayer = Replayer(
        backend, vision=vision, poll_interval_s=0.01, landing_zone_witness_mode=mode
    )
    located = []

    def resolve(step, *_a, **_k):
        if step.anchor is None:
            return None, None, None
        located.append(step.id)
        between(len(located))
        point = points[step.id]
        found = Resolution(rung="grounder", point=point, confidence=0.9, elapsed_ms=1.0)
        return found, None, None

    replayer._resolve_step = resolve
    report = replayer.run(
        Workflow(name="w", params={}, steps=steps),
        params={},
        bundle_dir=tmp_path,
        run_dir=tmp_path / "run",
    )
    return report.results[-1], backend


def _open_step(tmp_path, **anchor_fields) -> Step:
    (tmp_path / "templates").mkdir(exist_ok=True)
    (tmp_path / "templates" / "t.png").write_bytes(_crop(_form(), OPEN))
    return Step(
        id="open",
        intent="open the chart",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/t.png",
            region=OPEN,
            click_point=_centre(OPEN),
            ocr_text="Open chart",
            **anchor_fields,
        ),
    )


OTHER_RECORD = "Invoice 7   Contoso Limited, overdue"


def _screen_changes_before_the_click(tmp_path, changed: bytes):
    """The step is checked on one screen; ``changed`` shows from then on."""
    backend = _Backend([_form()])

    def swap(_step, *_a, **_k):
        backend.frames = [changed]

    replayer_gate = Replayer._entry_identity_gate_error

    def gate(self, step, *args, **kwargs):
        error = replayer_gate(self, step, *args, **kwargs)
        swap(step)
        return error

    located = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Replayer, "_entry_identity_gate_error", gate)
        result, backend = _run_grounded(
            tmp_path,
            [_open_step(tmp_path, identifier_region=BANNER)],
            backend,
            {"open": _centre(OPEN)},
            "enforce",
            between=located.append,
        )
    assert located[-1] >= 2, "the target must have been located again"
    assert [c.outcome for c in result.check_to_click] == ["reobserved"]
    return result, backend


def test_a_replacement_banner_is_not_compared_with_itself(tmp_path):
    """P1.4: looking again keeps the record the step was first checked on."""
    result, backend = _screen_changes_before_the_click(
        tmp_path, _form(record=OTHER_RECORD)
    )
    assert backend.events == []
    _refused(result.error, result, "identity_changed")
    [evidence] = result.landing_zone_witness
    assert evidence["identity_similarity"] < 0.85


def test_the_same_record_passes_after_looking_again(tmp_path):
    x, y, w, h = OPEN
    img = Image.open(io.BytesIO(_form()))
    ImageDraw.Draw(img).rectangle((x, y, x + w, y + h), outline="black", width=2)
    result, backend = _screen_changes_before_the_click(tmp_path, _png(img))
    assert result.ok and backend.events == [("click", *_centre(OPEN))]
    [evidence] = result.landing_zone_witness
    assert evidence["identity_similarity"] == pytest.approx(1.0)


@pytest.mark.parametrize("record", [OTHER_RECORD, None])
def test_a_banner_partly_off_the_screen_is_refused(tmp_path, record):
    """P1.4: scrolled up 45 px, all that is left of the banner is background."""

    def scrolled(png: bytes) -> bytes:
        out = Image.new("RGB", SIZE, (246, 247, 249))
        out.paste(Image.open(io.BytesIO(png)), (0, -45))
        return _png(out)

    x, y = _centre(OPEN)
    live = scrolled(_form(record=record) if record else _form())
    error, result, backend = _act(
        tmp_path,
        (x, y - 45),
        checked=scrolled(_form()),
        frames=[live],
        identifier_region=BANNER,
    )
    assert backend.events == []
    _refused(error, result, "identity_unavailable")
    assert result.landing_zone_witness[0]["identity_similarity"] is None


@pytest.mark.parametrize("bound", [False, True])
def test_identity_off_the_screen_is_refused_not_skipped(tmp_path, monkeypatch, bound):
    if bound:  # a delivery leased to the checked frame
        monkeypatch.setattr(
            Replayer, "_step_requires_remote_guarded_actuation", lambda *_a: True
        )
    error, result, backend = _act(
        tmp_path, _centre(OPEN), identifier_region=(0, -700, 900, 60)
    )
    assert backend.events == []
    _refused(error, result, "identity_unavailable")
    assert result.landing_zone_witness[0]["identity_similarity"] is None


class _FormBackend(_Backend):
    """A web form whose field never takes the text; the frame follows input."""

    url = "http://127.0.0.1/form"
    page_title = "form"
    page_count = 1

    def __init__(self, frame_for: Callable[[list[tuple]], bytes]):
        super().__init__([])
        self.frame_for = frame_for

    def screenshot(self) -> bytes:
        self.shots += 1
        return self.frame_for(self.events)

    def text_value_at(self, x: int, y: int) -> str:
        return ""

    def focused_text_value(self) -> str:
        return ""


def _gone_after_typing(events: list[tuple]) -> bytes:
    typed = any(kind == "type" for kind, *_ in events)
    return _form(label=None if typed else "Open chart")


CLICK = ("click", *_centre(OPEN))
RETRY = [CLICK, ("press", "ControlOrMeta+a"), ("type", "hello")]


@pytest.mark.parametrize(
    ("mode", "frame_for", "events", "witnessed"),
    [
        ("enforce", _gone_after_typing, [CLICK, ("type", "hello")], [False]),
        ("observe", _gone_after_typing, [CLICK, ("type", "hello"), *RETRY], [False]),
        ("off", _gone_after_typing, [CLICK, ("type", "hello"), *RETRY], []),
        ("enforce", lambda _e: _form(), [CLICK, ("type", "hello"), *RETRY], [True]),
    ],
)
def test_refocusing_an_earlier_steps_click_is_checked_too(
    tmp_path, mode, frame_for, events, witnessed
):
    """P1.5: a TYPE step with no target refocuses where the last click landed."""
    steps = [
        _open_step(tmp_path),
        Step(id="note", intent="type a note", action=ActionKind.TYPE, text="hello"),
    ]
    result, backend = _run_grounded(
        tmp_path, steps, _FormBackend(frame_for), {"open": _centre(OPEN)}, mode
    )
    assert result.step_id == "note" and result.input_retried is True
    assert backend.events == events
    assert [e["corroborated"] for e in result.landing_zone_witness] == witnessed
    if mode == "enforce" and witnessed == [False]:
        _refused(result.error, result, "blank_landing_zone")
        assert result.input_verified is False


def test_a_refused_refocus_says_input_was_already_sent(tmp_path):
    """P2.2: the step's own focusing click had gone out before the retry."""
    error, result, backend = _act(
        tmp_path,
        _centre(OPEN),
        action=ActionKind.TYPE,
        text="hello",
        backend=_FormBackend(_gone_after_typing),
    )
    assert backend.events == [CLICK, ("type", "hello")]
    _refused(error, result, "blank_landing_zone")
    assert result.delivery_attempted is True
    assert "no click was sent" not in error
    assert "this click was not sent, but the step had already sent input" in error
    assert [e["corroborated"] for e in result.landing_zone_witness] == [True, False]


@pytest.mark.parametrize("mode", ["enforce", "observe"])
def test_a_drag_checks_both_ends_on_its_last_frame(tmp_path, monkeypatch, mode):
    """P1.6: the source goes away while the drop point is being located."""
    backend = _Backend([_form()])
    backend.dropping = lambda: setattr(backend, "frames", [_form(label=None)])
    error, result, _ = _drag(
        tmp_path,
        monkeypatch,
        _centre(OPEN),
        _centre(DELETE),
        backend=backend,
        mode=mode,
    )
    ends = [e["corroborated"] for e in result.landing_zone_witness]
    assert ends == [False, True]
    if mode == "enforce":
        assert backend.shots == 1  # one frame for both ends
        assert backend.events == []
        _refused(error, result, "blank_landing_zone")
    else:
        assert error is None and len(backend.events) == 1


@pytest.mark.parametrize("stale", ["source", "drop"])
def test_a_drag_with_one_grounder_end_checks_both(tmp_path, monkeypatch, stale):
    """P1.6: the end a template found goes away while the other is located."""
    backend = _Backend([_form()])
    img = Image.open(io.BytesIO(_form()))
    x, y, w, h = OPEN if stale == "source" else DELETE
    ImageDraw.Draw(img).rectangle((x, y, x + w, y + h), fill=(246, 247, 249))
    backend.dropping = lambda: setattr(backend, "frames", [_png(img)])
    rungs = ("template", "grounder")
    error, result, _ = _drag(
        tmp_path,
        monkeypatch,
        _centre(OPEN),
        _centre(DELETE),
        backend=backend,
        rungs=rungs if stale == "source" else rungs[::-1],
    )
    assert backend.events == [] and backend.shots == 1
    ends = [e["corroborated"] for e in result.landing_zone_witness]
    assert ends == ([False, True] if stale == "source" else [True, False])
    assert error is not None and "no click was sent" in error


def test_a_drag_with_no_grounder_end_is_left_alone(tmp_path, monkeypatch):
    error, result, backend = _drag(
        tmp_path,
        monkeypatch,
        _centre(OPEN),
        (700, 450),
        rungs=("template", "template"),
    )
    assert error is None and len(backend.events) == 1
    assert result.landing_zone_witness == []


@pytest.mark.parametrize("source", ["grounder", "template"])
def test_a_good_drag_is_sent_once(tmp_path, monkeypatch, source):
    error, result, backend = _drag(
        tmp_path,
        monkeypatch,
        _centre(OPEN),
        _centre(DELETE),
        rungs=(source, "grounder"),
        identifier_region=BANNER,
    )
    assert error is None
    assert backend.events == [("drag", *_centre(OPEN), *_centre(DELETE))]
    assert [e["corroborated"] for e in result.landing_zone_witness] == [True, True]


class _NoFrameBeforeInput(_FormBackend):
    """Its screen can't be captured until some input has been sent."""

    def screenshot(self) -> bytes:
        if not self.events:
            raise RuntimeError("capture failed")
        return super().screenshot()


def _cv2_failure(*_a, **_k):
    raise type("error", (Exception,), {"__module__": "cv2"})("(-215) bad image")


@pytest.mark.parametrize("failure", ["frame", "reader"])
def test_a_witness_that_fails_never_changes_observe(tmp_path, failure):
    """P2.1: ``observe`` sends what ``off`` sends; ``enforce`` refuses."""

    def act(mode: str):
        frame = failure == "frame"
        return _act(
            tmp_path,
            _centre(OPEN),
            mode=mode,
            action=ActionKind.TYPE if frame else ActionKind.CLICK,
            text="hello" if frame else None,
            backend=(_NoFrameBeforeInput if frame else _FormBackend)(
                lambda _e: _form()
            ),
            reader=vision if frame else _Reader(_cv2_failure),
        )

    off_error, off_result, off = act("off")
    error, result, observed = act("observe")
    assert off.events and observed.events == off.events
    assert (error, result.safety_halt) == (off_error, off_result.safety_halt)
    first = result.landing_zone_witness[0]
    assert (first["reason"], first["corroborated"]) == ("evidence_unavailable", False)
    assert first["status"] == "not_checked"

    error, result, enforced = act("enforce")
    assert enforced.events == []
    _refused(error, result, "evidence_unavailable")


def test_unset_fields_are_left_out_on_every_supported_pydantic():
    """P2.3: ``exclude_if`` does nothing before pydantic 2.12."""
    names = ("landing_zone_witness", "surface", "duplicate_check")
    plain = StepResult(step_id="s", intent="i", ok=True)
    for data in (plain.model_dump(), json.loads(plain.model_dump_json())):
        assert not set(names) & set(data)
    for name in names:
        assert getattr(StepResult.model_fields[name], "exclude_if", None) is None
    full = plain.model_copy(
        update={
            "landing_zone_witness": [{"reason": "corroborated"}],
            "surface": "main",
            "duplicate_check": "exact",
        }
    )
    assert set(names) <= set(full.model_dump())
    assert StepResult.model_validate(full.model_dump()) == full


def test_the_witness_is_a_registered_verdict_site():
    """P2.4: its spec is tests/failopen/sites/landing_zone.py."""
    from openadapt_flow.verdict_sites import SITES
    from tests.failopen.harness import run_site
    from tests.failopen.sites import landing_zone

    assert verify_landing_zone.__verdict_site__ == landing_zone.SPEC.id
    assert SITES[landing_zone.SPEC.id] == landing_zone.SPEC.classes
    assert run_site(landing_zone.SPEC) == []


def test_empty_small_button_reference_refuses_live_delete_button(tmp_path):
    """Empty 60x24 button with outer border must never authorize live 'Delete'."""
    x, y, w, h = 165, 210, 60, 24
    cx, cy = x + w // 2, y + h // 2
    ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(ref_img).rectangle(
        (x + 3, y + 3, x + w - 4, y + h - 4), fill=(37, 99, 235)
    )
    live_img = ref_img.copy()
    ImageDraw.Draw(live_img).text(
        (cx, cy),
        "Delete",
        fill=(255, 255, 255),
        font=ImageFont.load_default(14),
        anchor="mm",
    )
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "empty.png").write_bytes(
        _crop(_png(ref_img), (x, y, w, h))
    )
    step = Step(
        id="s",
        intent="click button",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/empty.png",
            region=(x, y, w, h),
            click_point=(cx, cy),
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([_png(live_img)]), {"s": (cx, cy)}, "enforce"
    )
    assert backend.events == []
    [evidence] = result.landing_zone_witness
    assert evidence["patch_similarity"] == 0.0
    _refused(result.error, result, "patch_mismatch")


def test_stacked_edit_delete_buttons_refuse_click_across_seam(tmp_path):
    """Clicking inside adjacent 'Delete' (y=219) must not be seeded by 'Edit' across the seam."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    # Two adjacent 28px-tall buttons: Edit [190..217] and Delete [218..245].
    font = ImageFont.load_default(16)
    draw.rectangle((140, 190, 250, 217), fill=(37, 99, 235))
    draw.text((195, 204), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    draw.rectangle((140, 218, 250, 245), fill=(220, 38, 38))
    draw.text((195, 232), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    edit_crop = _crop(png, (140, 190, 110, 28))

    # Proposed click at (195, 219) lies inside Delete, 1px across the seam.
    error, result, backend = _act(
        tmp_path, (195, 219), checked=png, label="Edit", crop=edit_crop
    )
    assert backend.events == []
    [evidence] = result.landing_zone_witness
    assert evidence["observed_text"] == "Delete"
    _refused(error, result, "label_mismatch")

    # Proposed click inside Edit at (195, 204) still clicks cleanly.
    ok_err, _ok_res, ok_backend = _act(
        tmp_path, (195, 204), checked=png, label="Edit", crop=edit_crop
    )
    assert ok_err is None and ok_backend.events == [("click", 195, 204)]


@pytest.mark.parametrize(
    ("size", "off_centre"),
    [
        ((60, 32), (20, -10)),
        ((60, 32), (24, -10)),
        ((96, 96), (37, 0)),
    ],
)
def test_intact_off_centre_table_crops_still_match(size, off_centre):
    """Intact off-centre crops must corroborate while erased crops refuse."""
    x, y = _row_point(5)
    dx, dy = off_centre
    x += dx
    y += dy
    w, h = size
    crop = _crop(_table(), (x - w // 2, y - h // 2, w, h))
    intact = verify_landing_zone(_table(), (x, y), reference_crop_png=crop)
    assert intact.corroborated and intact.patch_similarity > 0.95
    erased = verify_landing_zone(_table_without(5), (x, y), reference_crop_png=crop)
    assert not erased.corroborated and erased.patch_similarity < 0.2


def test_off_centre_crop_refuses_click_across_table_row_rule(tmp_path):
    """Template alignment slack must never accept a click across a row boundary."""
    rx, ry = _row_point(5)
    x, y = rx + 20, ry - 10  # inside Ship row
    w, h = 60, 32
    box = (x - w // 2, y - h // 2, w, h)
    crop = _crop(_table(), box)
    # 5px higher lands above the horizontal row rule inside Hold.
    wrong_row = verify_landing_zone(_table(), (x, y - 5), reference_crop_png=crop)
    assert not wrong_row.corroborated and wrong_row.reason == "patch_mismatch"

    # Also verified end-to-end at 125% zoom through the real resolver.
    base = Image.open(io.BytesIO(_table()))
    zoomed = _png(
        base.resize(
            (int(round(base.width * 1.25)), int(round(base.height * 1.25))),
            resample=Image.Resampling.LANCZOS,
        )
    )
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "t.png").write_bytes(crop)
    step = Step(
        id="s",
        intent="ship row",
        action=ActionKind.CLICK,
        anchor=Anchor(template="templates/t.png", region=box, click_point=(x, y)),
    )
    zx, zy = int(round(x * 1.25)), int(round((y - 5) * 1.25))
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([zoomed]), {"s": (zx, zy)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")


def test_compact_16px_stacked_buttons_refuse_click_at_seam(tmp_path):
    """On compact 16px buttons where Edit's OCR box touches y=218, clicking y=218 must refuse."""
    img = Image.new("RGB", (400, 320), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(13)
    draw.rectangle((140, 202, 250, 217), fill=(37, 99, 235))
    draw.text((195, 210), "Edit", fill=(255, 255, 255), font=font, anchor="mm")
    draw.rectangle((140, 218, 250, 233), fill=(220, 38, 38))
    draw.text((195, 226), "Delete", fill=(255, 255, 255), font=font, anchor="mm")
    png = _png(img)
    edit_crop = _crop(png, (140, 202, 110, 16))

    error, result, backend = _act(
        tmp_path, (195, 218), checked=png, label="Edit", crop=edit_crop
    )
    assert backend.events == []
    _refused(error, result, "label_mismatch")

    ok_err, _ok_res, ok_backend = _act(
        tmp_path, (195, 210), checked=png, label="Edit", crop=edit_crop
    )
    assert ok_err is None and ok_backend.events == [("click", 195, 210)]


def test_empty_button_reference_refuses_newly_drawn_off_centre_icon(tmp_path):
    """Empty 64x36 blue button with 7px background must refuse a newly drawn white 'x' 19px left of centre."""
    cx, cy = 195, 222
    w, h = 64, 36
    x, y = cx - w // 2, cy - h // 2
    ref_img = Image.new("RGB", (400, 320), (245, 245, 245))
    ImageDraw.Draw(ref_img).rectangle(
        (x + 7, y + 7, x + w - 8, y + h - 8), fill=(37, 99, 235)
    )
    live_img = ref_img.copy()
    ld = ImageDraw.Draw(live_img)
    ix, iy = cx - 19, cy
    ld.line((ix - 4, iy - 4, ix + 4, iy + 4), fill=(255, 255, 255), width=2)
    ld.line((ix - 4, iy + 4, ix + 4, iy - 4), fill=(255, 255, 255), width=2)

    (tmp_path / "templates").mkdir()
    (tmp_path / "templates" / "empty.png").write_bytes(
        _crop(_png(ref_img), (x, y, w, h))
    )
    step = Step(
        id="s",
        intent="click button",
        action=ActionKind.CLICK,
        anchor=Anchor(
            template="templates/empty.png",
            region=(x, y, w, h),
            click_point=(cx, cy),
        ),
    )
    result, backend = _run_grounded(
        tmp_path, [step], _Backend([_png(live_img)]), {"s": (cx, cy)}, "enforce"
    )
    assert backend.events == []
    _refused(result.error, result, "patch_mismatch")
